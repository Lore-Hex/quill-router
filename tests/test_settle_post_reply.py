"""PR 2: observe the actual ASGI reply, not TestClient's background-task join."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import select
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import pytest

from clickhouse.ingest_operational_outbox import OperationalOutboxRow, drain_once
from tests.fakes.spanner import _FakeTransaction, make_fake_store
from tests.patience import HANG
from tests.test_operational_analytics import _Source, _Writer
from tests.test_settle_outbox_drain import (
    _make_key,
    _seed_credit,
    _settle_json,
    _typed_authorization,
    _typed_credit,
)
from trusted_router import post_commit
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import gateway
from trusted_router.storage import configure_store
from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
from trusted_router.storage_gcp_codec import json_body
from trusted_router.storage_models import ProviderBenchmarkSample


@pytest.fixture(autouse=True)
def optional_executor(monkeypatch: pytest.MonkeyPatch, reset_store: None) -> Any:
    # Override conftest's inline executor. Drain before monkeypatch/store cleanup;
    # production shutdown intentionally drops work instead.
    executor = post_commit.PostCommitExecutor()
    monkeypatch.setattr(post_commit, "POST_COMMIT", executor)
    yield executor
    try:
        assert executor.wait_idle(timeout=None)
    finally:
        executor.close()
    assert executor.in_flight == 0


@pytest.fixture
def scenario(monkeypatch: pytest.MonkeyPatch, one_commit_scenario: Any) -> Any:
    """The durable two-commit settle, whose optional writes run after the reply.

    A one-commit settle (the happy path) has no optional write left to run
    after the reply: its benchmark rides in the money commit. Every deviation
    falls back to this flow, so its post-reply guarantees stay load-bearing.
    The one-commit attempt declines exactly as it does on any deviation.
    """
    from trusted_router.storage_gcp import SpannerStore

    def declined(self: Any, *_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(SpannerStore, "typed_settle_one_commit_result", declined)
    return one_commit_scenario


@pytest.fixture
def one_commit_scenario(monkeypatch: pytest.MonkeyPatch) -> Any:
    store, db = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        request_record_write_mode="typed",
    )
    store.generation_store._analytics_outbox = SpannerAnalyticsOutbox(db, store._param_types)
    configure_store(store)
    ws = "ws-post-reply"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    # Unrelated bookkeeping is already covered separately. Keep operation
    # counts scoped to settlement and its mirrors, with broadcast enqueue real.
    monkeypatch.setattr(gateway, "record_successful_api_call_safely", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "should_drain_inline", lambda settings: False)
    monkeypatch.setattr(
        "trusted_router.services.budget_alerts.maybe_send_budget_alerts",
        lambda **kw: None,
    )
    app = create_app(
        Settings(environment="test", settle_outbox_enabled=True),
        configure_store_arg=False,
        init_observability=False,
    )
    # Observe the registered route response before BaseHTTPMiddleware
    # re-streams its already-sent body concurrently with background work.
    app.state.original_middleware = list(app.user_middleware)
    app.user_middleware.clear()
    return store, db, auth, app


async def _request(
    app: Any, body: dict[str, Any], on_reply: Callable[[], None], *, refund: bool = False,
) -> dict[str, Any]:
    path = "/v1/internal/gateway/refund" if refund else "/v1/internal/gateway/settle"
    payload = json.dumps(body).encode()
    received = False
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            on_reply()

    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"content-type", b"application/json"), (b"host", b"testserver")],
        "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }, receive, send)
    assert messages[0]["status"] == 200, messages
    return json.loads(b"".join(m.get("body", b"") for m in messages))


def _counts(db: Any) -> tuple[int, int, int, int, int]:
    return (db.snapshot_execute_sql_calls, db.transaction_execute_sql_calls,
            db.transaction_execute_update_calls, db.transaction_batch_update_calls,
            db.commits)


@pytest.mark.parametrize("cold", [False, True])
def test_reply_operation_count_and_exact_background_payloads(
    scenario: Any, monkeypatch: pytest.MonkeyPatch, optional_executor: Any, cold: bool,
) -> None:
    from trusted_router import storage_gcp_authorize as finalize

    store, db, auth, app = scenario
    now = dt.datetime.now(dt.UTC)
    db.typed["tr_key_limit"][(auth.key_hash, 0)].update(
        day_start=now, week_start=now, month_start=now,
    )
    db.name = "projects/test/instances/test/databases/c1"
    monkeypatch.setattr(finalize, "_OUTBOX_AVAILABILITY_CACHE", {})
    if not cold:
        assert finalize._outbox_table_available(db, store._param_types)
    start = _counts(db)
    reply_counts: list[tuple[int, ...]] = []
    transactions: list[tuple[Any, str]] = []
    original = _FakeTransaction.execute_update

    def spy(self: Any, sql: str, **kwargs: Any) -> int:
        transactions.append((self, sql))  # retain objects: id reuse cannot alias commits
        return original(self, sql, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_update", spy)

    def on_reply() -> None:
        reply_counts.append(tuple(a - b for a, b in zip(_counts(db), start, strict=True)))
        assert db.gateway_authorizations[auth.id]["settled"] is True
        assert db.settle_outbox[(auth.id, "settle")]["status"] == "done"
        assert len(db.generation_records) == len(db.operational_analytics_outbox) == 1
        assert db.analytics_outbox == []

    response = asyncio.run(_request(app, _settle_json(auth.id), on_reply))
    assert response["data"]["disposition"] == "finalized"
    assert optional_executor.wait_idle()
    # Claim, typed finalization, done, retention and evidence share one batch.
    # C1 folds credit/key and the debt check: 7 warm / 8 cold operations.
    assert reply_counts == [(2 + int(cold), 1, 0, 2, 2)]
    assert tuple(a - b for a, b in zip(_counts(db), start, strict=True)) == (3 + int(cold), 1, 1, 2, 3)
    [activity_tx] = [tx for tx, sql in transactions if sql.startswith("INSERT INTO tr_operational_analytics_outbox")]
    [generation_tx] = [tx for tx, sql in transactions if sql.startswith("INSERT INTO tr_generation")]
    credit_tx = [tx for tx, sql in transactions if sql.startswith("UPDATE tr_credit_balance")]
    assert activity_tx is generation_tx and activity_tx in credit_tx
    [benchmark_tx] = [tx for tx, sql in transactions if sql.startswith("INSERT INTO tr_analytics_outbox")]
    assert benchmark_tx is not activity_tx
    [record] = db.generation_records.values()
    generation = store.get_generation(record["generation_id"])
    assert generation is not None
    expected = ProviderBenchmarkSample.from_generation(generation)
    [benchmark] = db.analytics_outbox
    assert benchmark["event_id"] == expected.id
    assert json.loads(benchmark["payload"]) == json.loads(json_body(expected))


@pytest.mark.parametrize("refund", [False, True])
def test_one_commit_reply_carries_every_write_and_leaves_nothing_optional(
    one_commit_scenario: Any, monkeypatch: pytest.MonkeyPatch, optional_executor: Any,
    refund: bool,
) -> None:
    """The happy path commits once, before the reply, with its benchmark inside
    that commit. Nothing is left for the post-reply executor, and nothing
    commits after the reply (before: the enqueue and finalize commits, then a
    post-reply benchmark commit)."""
    store, db, auth, app = one_commit_scenario
    start = _counts(db)
    submitted: list[str] = []
    real_submit = optional_executor.submit

    def spy(task: Any, *args: Any, **kwargs: Any) -> None:
        submitted.append(task.__name__)
        real_submit(task, *args, **kwargs)

    monkeypatch.setattr(optional_executor, "submit", spy)
    kind = "refund" if refund else "settle"
    reply_counts: list[tuple[int, ...]] = []

    def on_reply() -> None:
        reply_counts.append(tuple(a - b for a, b in zip(_counts(db), start, strict=True)))
        assert db.gateway_authorizations[auth.id]["settled"] is True
        assert db.settle_outbox[(auth.id, kind)]["status"] == "done"
        assert len(db.analytics_outbox) == 1
        records = 0 if refund else 1
        assert len(db.generation_records) == len(db.operational_analytics_outbox) == records

    body = _settle_json(auth.id)
    if refund:
        body.update(status="error", error_status=503, error_type="provider_error")
    response = asyncio.run(_request(app, body, on_reply, refund=refund))
    assert response["data"]["disposition"] == "finalized"
    assert optional_executor.wait_idle()
    assert submitted == []
    # One read-write commit carries everything, and it lands before the reply.
    assert reply_counts[0][4] == 1
    assert _counts(db)[4] - start[4] == 1
    assert len(db.analytics_outbox) == 1
    [benchmark] = db.analytics_outbox
    if refund:
        assert json.loads(benchmark["payload"])["status"] == "error"
    else:
        [record] = db.generation_records.values()
        generation = store.get_generation(record["generation_id"])
        assert generation is not None
        expected = ProviderBenchmarkSample.from_generation(generation)
        assert benchmark["event_id"] == expected.id
        assert json.loads(benchmark["payload"]) == json.loads(json_body(expected))


@pytest.mark.parametrize("target", ["benchmark_outbox", "refund_outbox"])
@pytest.mark.parametrize("fail", [False, True])
def test_stalled_or_failing_writes_do_not_hold_the_reply(
    scenario: Any, monkeypatch: pytest.MonkeyPatch, target: str, fail: bool,
    optional_executor: Any,
) -> None:
    store, db, auth, app = scenario
    # Exercise the full HTTP middleware stack for the latency guarantee.
    app.user_middleware = app.state.original_middleware
    replied, entered, release = threading.Event(), threading.Event(), threading.Event()
    owner, name = SpannerAnalyticsOutbox, "enqueue"
    original = getattr(owner, name)

    def blocked(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(HANG), "test did not release stalled write"
        if fail:
            raise TimeoutError("simulated write deadline")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, blocked)
    body = _settle_json(auth.id)
    if target.startswith("refund"):
        body.update(status="error", error_status=503, error_type="provider_error")
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(asyncio.run, _request(app, body, replied.set, refund=target.startswith("refund")))
        try:
            assert replied.wait(HANG), "settle reply waited for optional write"
            assert entered.wait(HANG)
            assert optional_executor.in_flight == 1, "optional write must still be stalled"
            assert future.result(timeout=HANG)["data"]["disposition"] == "finalized"
            assert len(db.operational_analytics_outbox) == (0 if target.startswith("refund") else 1)
        finally:
            release.set()
        response = future.result(timeout=HANG)
    assert optional_executor.wait_idle()
    assert response["data"]["disposition"] == "finalized"
    assert db.reservations[auth.credit_reservation_id]["settled"] is True


class _ProcessStopped(BaseException):
    pass


def test_restart_after_reply_repairs_activity_and_preserves_durable_broadcast(scenario: Any) -> None:
    store, db, auth, app = scenario
    destination = store.create_broadcast_destination(
        workspace_id=auth.workspace_id, type="webhook", name="durable",
        endpoint="https://example.invalid/events",
    )

    def stop_at_reply() -> None:
        assert db.gateway_authorizations[auth.id]["settled"] is True
        assert len(db.operational_analytics_outbox) == 1
        assert not db.analytics_outbox
        raise _ProcessStopped()

    with pytest.raises(_ProcessStopped):
        asyncio.run(_request(app, _settle_json(auth.id), stop_at_reply))
    # The worker starts using only committed rows, with no response task alive.
    [event] = db.operational_analytics_outbox
    row = OperationalOutboxRow(
        shard=event["shard"], commit_ts=dt.datetime.now(dt.UTC),
        event_kind=event["event_kind"], event_id=event["event_id"], payload=event["payload"],
    )
    source, writer = _Source([row]), _Writer(failures=1)
    with pytest.raises(RuntimeError, match="ClickHouse unavailable"):
        drain_once(source, writer, batch_size=10)
    assert not source.deleted
    result = drain_once(source, writer, batch_size=10)
    assert result.inserted == 1 and source.deleted == [row]
    assert writer.batches[0] == writer.batches[1]
    jobs = store.due_broadcast_deliveries()
    assert len(jobs) == 1
    assert jobs[0].destination_id == destination.id
    assert jobs[0].generation_id == event["event_id"]
    assert jobs[0].settle_body["request_id"] == "req-settle"
    assert "client" not in jobs[0].settle_body
    assert "price_tier_input_tokens" not in jobs[0].settle_body


def test_unexpected_background_error_does_not_abort_later_tasks(
    scenario: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    optional_executor: Any,
) -> None:
    store, db, auth, app = scenario
    later: list[str] = []

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("unexpected analytics failure")

    monkeypatch.setattr(type(store.generation_store), "post_commit_analytics", fail)
    monkeypatch.setattr(gateway, "record_successful_api_call_safely", lambda *a, **kw: later.append("ran"))
    response = asyncio.run(_request(app, _settle_json(auth.id), lambda: None))
    assert response["data"]["disposition"] == "finalized"
    assert optional_executor.wait_idle()
    assert later == ["ran"]
    assert "settle_post_commit_analytics_failed" in caplog.text


# Each limit in the saturation test detects a hang; none measures latency.
# The optional work stays stalled until the test releases it, so a reply or an
# authorize thread that waited for it would never come, and any finite limit
# proves the property. A five-second limit here is the likely cause of one CI
# failure, so the limit sits far above anything a slow runner does.
HANG_SECONDS = 60.0


@pytest.mark.parametrize("refund", [False, True])
def test_saturation_is_bounded_and_does_not_borrow_authorize_tokens(
    scenario: Any, monkeypatch: pytest.MonkeyPatch, optional_executor: Any, refund: bool,
) -> None:
    store, db, auth, app = scenario
    release = threading.Event()
    entered = threading.Barrier(post_commit.WORKERS + 1)
    write_lock = threading.Lock()
    started: list[str] = []
    # Block the optional RPC stage. The first four chains remain stalled
    # throughout admission; every queued stage also sees the gate.
    def stall(original: Any) -> Any:
        def blocked(*args: Any, **kwargs: Any) -> Any:
            with write_lock:
                started.append(threading.current_thread().name)
                first_workers = len(started) <= post_commit.WORKERS
            # No limit of their own: the test body breaks the barrier on
            # every failing exit, and its finally always sets release.
            if first_workers:
                entered.wait()
            release.wait()
            # The in-memory transaction fake isn't a concurrent database.
            with write_lock:
                return original(*args, **kwargs)
        return blocked

    monkeypatch.setattr(SpannerAnalyticsOutbox, "enqueue", stall(SpannerAnalyticsOutbox.enqueue))
    count = post_commit.MAX_IN_FLIGHT + 16
    _typed_credit(db, auth.workspace_id)["total_credits"] = 10**12
    key = _make_key(store, auth.workspace_id, limit=None)
    authorizations = [auth] + [
        _typed_authorization(store, workspace_id=auth.workspace_id, key_hash=key.hash)
        for _ in range(count - 1)
    ]
    replies: list[str] = []
    submitted_payloads: list[Any] = []
    original_submit = optional_executor.submit

    def spy(task: Any, *args: Any, **kwargs: Any) -> None:
        submitted_payloads.append(args[0])
        original_submit(task, *args, **kwargs)

    monkeypatch.setattr(optional_executor, "submit", spy)

    async def unstalled(awaitable: Any, what: str) -> Any:
        try:
            return await asyncio.wait_for(awaitable, timeout=HANG_SECONDS)
        except TimeoutError:
            raise AssertionError(f"{what} while optional work was stalled") from None

    failed: list[BaseException] = []

    async def drive() -> None:
        tasks = []
        try:
            limiter = anyio.to_thread.current_default_thread_limiter()
            assert limiter.borrowed_tokens == 0
            # Replies, rather than ASGI completion, pace the next request:
            # this reproduces Cloud Run releasing its concurrency slots.
            for authorization in authorizations:
                replied = asyncio.Event()

                def on_reply(
                    authorization_id: str = authorization.id, event: asyncio.Event = replied,
                ) -> None:
                    replies.append(authorization_id)
                    event.set()

                body = _settle_json(authorization.id)
                if refund:
                    body.update(status="error", error_status=503, error_type="provider_error")
                tasks.append(asyncio.create_task(_request(app, body, on_reply, refund=refund)))
                await unstalled(replied.wait(), f"request {len(tasks)} got no reply")
                await asyncio.sleep(0)
                assert optional_executor.in_flight <= post_commit.MAX_IN_FLIGHT
            assert len(replies) == count
            # Let unrelated, unchanged response tasks finish before measuring
            # the shared limiter. Optional RPCs remain blocked by release.
            responses = await unstalled(asyncio.gather(*tasks), "requests did not finish")
            assert all(r["data"]["disposition"] == "finalized" for r in responses)
            assert limiter.borrowed_tokens == 0
            # Even if optional work consumes all 40 AnyIO tokens, the
            # authorize probe must start BEFORE we release the stalled RPCs.
            authorize_started = threading.Event()
            probe = asyncio.create_task(anyio.to_thread.run_sync(authorize_started.set))
            tasks.append(probe)
            await unstalled(asyncio.shield(probe), "authorize thread did not start")
            assert authorize_started.is_set()
            assert limiter.borrowed_tokens == 0
            assert optional_executor.in_flight == post_commit.MAX_IN_FLIGHT
            assert sum(optional_executor.drops.values()) == 16
        except BaseException as exc:
            # Tell the test body now. A failed driver sends no more requests,
            # so the barrier may never fill, and the cleanup below lasts as
            # long as the slowest request.
            failed.append(exc)
            entered.abort()
            raise
        finally:
            # Also clean up mutations that deliberately use the shared pool.
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    # Main test thread participates in the barrier without using AnyIO.
    with ThreadPoolExecutor(max_workers=1) as driver:
        future = driver.submit(asyncio.run, drive())
        try:
            # Twice the driver's limit, so a hung step there reports first.
            entered.wait(timeout=2 * HANG_SECONDS)
            future.result(timeout=2 * HANG_SECONDS)
        except BaseException as exc:
            # An interrupt leaves the barrier intact; free the workers.
            entered.abort()
            # The driver's own failure is the cause of either; report that.
            if failed and isinstance(exc, (threading.BrokenBarrierError, TimeoutError)):
                raise failed[0] from None
            raise
        finally:
            release.set()
    assert optional_executor.wait_idle(timeout=HANG_SECONDS)
    assert optional_executor.in_flight == 0
    assert len(started) == post_commit.MAX_IN_FLIGHT
    assert all(name.startswith("settle-post-commit") for name in started)
    admitted = submitted_payloads[:post_commit.MAX_IN_FLIGHT]
    expected = [
        payload if refund else ProviderBenchmarkSample.from_generation(payload)
        for payload in admitted
    ]
    assert len(db.analytics_outbox) == len(expected) == post_commit.MAX_IN_FLIGHT
    assert {row["event_id"]: json.loads(row["payload"]) for row in db.analytics_outbox} == {
        sample.id: json.loads(json_body(sample)) for sample in expected
    }


def test_full_executor_submission_does_not_wait_for_a_slot(
    optional_executor: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    release = threading.Event()

    def stalled() -> None:
        assert release.wait(HANG)

    try:
        for _ in range(post_commit.MAX_IN_FLIGHT):
            optional_executor.submit(stalled)
        with ThreadPoolExecutor(max_workers=1) as reply_thread:
            future = reply_thread.submit(optional_executor.submit, stalled)
            try:
                future.result(timeout=HANG)
                for _ in range(10):
                    optional_executor.submit(stalled)
                assert optional_executor.drops == {"stalled": 11}
                assert caplog.text.count("post_commit_dropped kind=stalled") == 1
            finally:
                release.set()
    finally:
        release.set()


def test_executor_releases_slots_on_task_and_submission_failure(
    optional_executor: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> None:
        raise RuntimeError("unexpected task failure")

    optional_executor.submit(fail)
    assert optional_executor.wait_idle()
    assert optional_executor.in_flight == 0
    assert "post_commit_task_failed kind=fail" in caplog.text
    # Unexpected dispatch failures must return the admission slot too.
    def reject(*args: Any) -> None:
        raise RuntimeError("dispatch failed")

    monkeypatch.setattr(optional_executor, "_dispatch", reject)
    optional_executor.submit(fail)
    assert optional_executor.in_flight == 0
    assert optional_executor.drops == {"fail": 1}
    assert "post_commit_submission_failed kind=fail" in caplog.text


@pytest.mark.parametrize("close", [False, True])
def test_saturated_executor_does_not_delay_exit_or_atexit(close: bool) -> None:
    # A normal interpreter exit, not os._exit or a signal. Never release the
    # running chains: daemon workers must not precede ordinary atexit flushes.
    code = """
import atexit
import threading
import time
from trusted_router.post_commit import PostCommitExecutor, WORKERS, MAX_IN_FLIGHT
pool = PostCommitExecutor()
entered = threading.Barrier(WORKERS + 1)
release = threading.Event()
def blocked():
    entered.wait(timeout=120)
    release.wait()
for _ in range(WORKERS):
    pool.submit(blocked)
entered.wait(timeout=120)
for _ in range(MAX_IN_FLIGHT - WORKERS):
    pool.submit(release.wait)
assert pool.in_flight == MAX_IN_FLIGHT
atexit.register(lambda: print("ATEXIT_FLUSHED", flush=True))
print("READY", flush=True)
input()
never = threading.Lock()
never.acquire()
def wait(*args, **kwargs):
    # The exit is the main thread's. A worker may get to its own wait only now.
    if threading.current_thread() is not threading.main_thread():
        never.acquire()
    print("WAITED", flush=True)
threading.Condition.wait = threading.Event.wait = threading.Thread.join = time.sleep = wait
"""
    if close:
        code += "pool.close()\n"
    env = {**os.environ, "PYTHONPATH": str(Path(post_commit.__file__).resolve().parents[1])}
    with subprocess.Popen(  # noqa: S603 - fixed local interpreter and script
        [sys.executable, "-c", code], env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], HANG)[0], "child never became ready"
            assert process.stdout.readline().strip() == "READY"
            # Only now let the saturated child reach close and ordinary
            # finalization. Its workers never end, so an exit that joined them
            # would hang; one that waited a while for them prints WAITED.
            stdout, stderr = process.communicate(input="\n", timeout=HANG)
            assert process.returncode == 0, stderr
            assert stdout.split() == ["ATEXIT_FLUSHED"]
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()


def test_app_shutdown_drops_queue_and_rejects_later_submissions(
    optional_executor: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    app = create_app(Settings(environment="test"), init_observability=False)
    entered = threading.Barrier(post_commit.WORKERS + 1)
    release = threading.Event()
    ran: list[str] = []

    def blocked() -> None:
        entered.wait(timeout=HANG)
        assert release.wait(HANG)

    def queued() -> None:
        ran.append("queued")

    def after_close() -> None:
        ran.append("after_close")

    async def shutdown() -> None:
        async with app.router.lifespan_context(app):
            pass

    try:
        for _ in range(post_commit.WORKERS):
            optional_executor.submit(blocked)
        entered.wait(timeout=HANG)
        for _ in range(post_commit.MAX_IN_FLIGHT - post_commit.WORKERS):
            optional_executor.submit(queued)
        asyncio.run(shutdown())
        assert optional_executor.in_flight == post_commit.WORKERS
        assert optional_executor.drops == {"queued": 60}
        optional_executor.submit(after_close)
        optional_executor.submit(after_close)
        assert optional_executor.drops == {"queued": 60, "after_close": 2}
        asyncio.run(shutdown())
        assert caplog.text.count("post_commit_closed") == 1
        assert "queued_dropped=60 active_abandoned=4 dropped_total=60" in caplog.text
    finally:
        release.set()
        assert optional_executor.wait_idle()
    assert ran == []


def test_task_failure_keeps_worker_available(optional_executor: Any) -> None:
    def fail() -> None:
        raise RuntimeError("unexpected")

    # More failures than workers: losing a worker on exception would wedge.
    for _ in range(post_commit.WORKERS * 2):
        optional_executor.submit(fail)
    assert optional_executor.wait_idle()
    completed = threading.Event()
    optional_executor.submit(completed.set)
    assert completed.wait(HANG)
