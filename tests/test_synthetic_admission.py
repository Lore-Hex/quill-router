from __future__ import annotations

import asyncio
import datetime as dt
import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.loop_clock import skip_waits
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import synthetic as synthetic_routes

_OBSERVER_TOKEN = "observer-admission-token"  # noqa: S105 - test token.
_HANG_GUARD_SECONDS = 120.0


class _LoopProxy:
    """The running loop, but for its time, which is the test's."""

    def __init__(self, clock: list[float]) -> None:
        self._loop = asyncio.get_running_loop()
        self._clock = clock

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loop, name)

    def time(self) -> float:
        return self._clock[0]


class _AsyncioProxy:
    """Wrap asyncio for synthetic_routes without touching the stdlib module."""

    def __init__(self, wait_fn: Callable[..., Any], clock: list[float]) -> None:
        self._wait_fn = wait_fn
        self._clock = clock

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def get_running_loop(self) -> _LoopProxy:
        return _LoopProxy(self._clock)

    get_event_loop = get_running_loop

    async def wait(self, fs: Any, *, timeout: float | None = None, **kwargs: Any) -> Any:
        return await self._wait_fn(fs, timeout=timeout, **kwargs)


class _Runs(set[Any]):
    """The route's background runs. Each is taken out as it ends, after it
    gave its slot back, and a thread can wait for the last."""

    def __init__(self) -> None:
        super().__init__()
        self._changed = threading.Condition()

    def add(self, run: Any) -> None:
        with self._changed:
            super().add(run)

    def discard(self, run: Any) -> None:
        with self._changed:
            super().discard(run)
            self._changed.notify_all()

    def all_over(self) -> bool:
        with self._changed:
            return self._changed.wait_for(lambda: not self, timeout=_HANG_GUARD_SECONDS)


@pytest.fixture(autouse=True)
def background_runs(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Runs]:
    runs = _Runs()
    monkeypatch.setattr(synthetic_routes, "_BACKGROUND_RUNS", runs)
    synthetic_routes._OPERATION_RATE_LIMITS.reset()  # noqa: SLF001
    synthetic_routes._note_remediator_finished()  # noqa: SLF001
    yield runs
    assert runs.all_over()
    synthetic_routes._OPERATION_RATE_LIMITS.reset()  # noqa: SLF001


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The routes' clock, which only a test moves. So a limit counted from the
    request's start and one counted from the wait's are the same."""
    now = [100.53125]
    monkeypatch.setattr(synthetic_routes, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def _client(
    *,
    raise_server_exceptions: bool = True,
    **settings_overrides: Any,
) -> TestClient:
    settings_overrides.setdefault("synthetic_remediator_deadline_seconds", _HANG_GUARD_SECONDS)
    settings_overrides.setdefault("synthetic_run_deadline_seconds", _HANG_GUARD_SECONDS)
    # The application's own remediator runs five seconds after it starts.
    settings_overrides.setdefault("remediator_in_process_enabled", False)
    settings = Settings(
        environment="test",
        service_surface="internal",
        internal_gateway_token="billing-admission-token",  # noqa: S106
        observer_internal_token=_OBSERVER_TOKEN,
        rate_limit_internal_per_window=10_000,
        **settings_overrides,
    )
    return TestClient(
        create_app(settings, init_observability=False),
        raise_server_exceptions=raise_server_exceptions,
    )


def _headers() -> dict[str, str]:
    return {"x-trustedrouter-internal-token": _OBSERVER_TOKEN}


def test_detached_synthetic_runs_are_single_flight_and_share_scheduler_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    run_calls = 0
    body_calls = 0
    original_json_body = synthetic_routes.json_body

    async def tracked_json_body(request: object) -> dict[str, object]:
        nonlocal body_calls
        body_calls += 1
        return await original_json_body(request)  # type: ignore[arg-type]

    async def blocked(
        _settings: Settings,
        _body: dict[str, object],
    ) -> dict[str, object]:
        nonlocal run_calls
        run_calls += 1
        started.set()
        await asyncio.to_thread(release.wait)
        return {"data": {"recorded": 0}}

    monkeypatch.setattr(synthetic_routes, "json_body", tracked_json_body)
    monkeypatch.setattr(synthetic_routes, "_run_and_record", blocked)
    with _client() as client:
        try:
            first = client.post(
                "/v1/internal/synthetic/run",
                headers=_headers(),
                json={"detach": True, "rotation_count": 8},
            )
            assert first.status_code == 202
            assert started.wait(timeout=_HANG_GUARD_SECONDS)

            overlaps = [
                client.post(
                    "/v1/internal/synthetic/run",
                    headers=_headers(),
                    json={"detach": True, "rotation_count": 8},
                )
                for _ in range(20)
            ]
            scheduler_result = asyncio.run(
                synthetic_routes.run_synthetic_pass(
                    client.app.state.settings,
                    rotation_count=8,
                )
            )

            assert {response.status_code for response in overlaps} == {429}
            assert all(response.headers["retry-after"] for response in overlaps)
            assert scheduler_result == {
                "data": {"scheduled": False, "reason": "already_running"}
            }
            assert run_calls == 1
            assert body_calls == 1
        finally:
            release.set()


def test_detached_run_deadline_releases_slot_and_logs_tripwire(
    background_runs: _Runs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = threading.Event()
    deadline_armed = threading.Event()
    expire_deadline = threading.Event()
    run_calls = 0

    async def blocked_forever(
        _settings: Settings,
        _body: dict[str, object],
    ) -> dict[str, object]:
        nonlocal run_calls
        run_calls += 1
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def controlled_deadline(
        run: object,
        *,
        timeout: float,
    ) -> dict[str, object]:
        assert timeout == 0.2
        task = asyncio.ensure_future(run)  # type: ignore[arg-type]
        # Let the child reach the blocked backend before exposing the explicit
        # deadline control to the request thread.
        await asyncio.sleep(0)
        assert started.is_set()
        deadline_armed.set()
        assert await asyncio.to_thread(expire_deadline.wait, _HANG_GUARD_SECONDS)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        raise TimeoutError

    monkeypatch.setattr(synthetic_routes, "_run_and_record", blocked_forever)
    monkeypatch.setattr(synthetic_routes, "_wait_for_run_deadline", controlled_deadline)
    with caplog.at_level("ERROR"), _client(synthetic_run_deadline_seconds=0.2) as client:
        try:
            first = client.post(
                "/v1/internal/synthetic/run",
                headers=_headers(),
                json={"detach": True, "rotation_count": 8},
            )
            assert first.status_code == 202
            assert deadline_armed.wait(timeout=_HANG_GUARD_SECONDS), (
                "detached run did not arm its deadline"
            )
            assert started.is_set()

            # The test controls expiration, so this request necessarily lands
            # while the first run still owns admission.
            overlap = client.post(
                "/v1/internal/synthetic/run",
                headers=_headers(),
                json={"detach": True},
            )
            assert overlap.status_code == 429

            expire_deadline.set()
            assert background_runs.all_over()

            recovered = client.post(
                "/v1/internal/synthetic/run",
                headers=_headers(),
                json={"detach": True, "monitor_region": "recovered"},
            )
            assert recovered.status_code == 202
        finally:
            expire_deadline.set()

    deadline_logs = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("synthetic.run_deadline_exceeded")
    ]
    assert deadline_logs
    assert "elapsed_seconds=" in deadline_logs[0]
    assert "rotation_count" in deadline_logs[0]
    assert run_calls == 2


def test_a_run_ends_at_its_deadline_and_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline the next test stands in for, on the loop's own clock: a run
    is cancelled when its time is over and no sooner, and one that ends before
    it returns its answer at once. Either way the slot is free again."""
    # Less than a second, as the next test sets the route's.
    settings = Settings(environment="test", synthetic_run_deadline_seconds=0.2)

    async def scenario() -> None:
        skip_waits(monkeypatch)
        clock = asyncio.get_running_loop().time
        free = threading.BoundedSemaphore(1)
        cancelled: list[float] = []

        async def stuck(_settings: Settings, _body: dict[str, Any]) -> dict[str, Any]:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(clock())
                raise
            raise AssertionError("unreachable")

        async def quick(_settings: Settings, _body: dict[str, Any]) -> dict[str, Any]:
            return {"data": {"recorded": 3}}

        async def run() -> dict[str, Any]:
            assert free.acquire(blocking=False)
            slot = synthetic_routes._HeldOperationSlot(free)  # noqa: SLF001
            return await synthetic_routes._run_with_deadline(settings, {}, slot)  # noqa: SLF001

        began = clock()
        monkeypatch.setattr(synthetic_routes, "_run_and_record", stuck)
        with pytest.raises(TimeoutError):
            await run()
        ended = clock()
        assert [ended - began, cancelled[0] - began] == pytest.approx([0.2, 0.2]) and len(cancelled) == 1
        monkeypatch.setattr(synthetic_routes, "_run_and_record", quick)
        assert await run() == {"data": {"recorded": 3}}
        assert clock() == ended
        assert free.acquire(blocking=False)

    asyncio.run(scenario())


def test_synchronous_run_deadline_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    # Checked after the requests: raised inside one, it would be the 500 that
    # the test expects.
    budgets: list[float] = []
    cancelled: list[bool] = []

    async def blocked_forever(
        _settings: Settings,
        _body: dict[str, object],
    ) -> dict[str, object]:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def immediate(
        _settings: Settings,
        _body: dict[str, object],
    ) -> dict[str, object]:
        return {"data": {"recorded": 0}}

    async def controlled_deadline(
        run: Any,
        *,
        timeout: float,
    ) -> dict[str, object]:
        budgets.append(timeout)
        if len(budgets) == 1:
            task = asyncio.ensure_future(run)
            await asyncio.wait_for(started.wait(), timeout=_HANG_GUARD_SECONDS)
            task.cancel()
            await asyncio.wait([task], timeout=_HANG_GUARD_SECONDS)
            cancelled.append(task.cancelled())
            raise TimeoutError
        return await asyncio.wait_for(run, timeout=_HANG_GUARD_SECONDS)

    monkeypatch.setattr(synthetic_routes, "_run_and_record", blocked_forever)
    monkeypatch.setattr(synthetic_routes, "_wait_for_run_deadline", controlled_deadline)
    with _client(
        synthetic_run_deadline_seconds=0.2,
        raise_server_exceptions=False,
    ) as client:
        timed_out = client.post(
            "/v1/internal/synthetic/run",
            headers=_headers(),
            json={},
        )
        assert timed_out.status_code == 500

        monkeypatch.setattr(synthetic_routes, "_run_and_record", immediate)
        recovered = client.post(
            "/v1/internal/synthetic/run",
            headers=_headers(),
            json={},
        )
        assert recovered.status_code == 200

    assert budgets == [0.2, 0.2]
    assert started.is_set() and cancelled == [True]


def test_remediator_deadline_keeps_slot_until_abandoned_worker_exits(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    clock: list[float],
) -> None:
    started = threading.Event()
    release = threading.Event()
    calls = 0
    wait_calls = 0
    worker_names: list[str] = []

    def first_call_blocks(_settings: Settings) -> list[object]:
        nonlocal calls
        calls += 1
        worker_names.append(threading.current_thread().name)
        if calls == 1:
            started.set()
            assert release.wait(timeout=_HANG_GUARD_SECONDS)
        return []

    async def controlled_wait(fs: Any, *, timeout: float | None = None, **kwargs: Any) -> Any:
        nonlocal wait_calls
        wait_calls += 1
        assert timeout == pytest.approx(0.2)
        if wait_calls == 1:
            assert await asyncio.to_thread(started.wait, _HANG_GUARD_SECONDS)
            clock[0] += timeout
            return set(), set(fs)
        return await asyncio.wait(fs, timeout=_HANG_GUARD_SECONDS, **kwargs)

    monkeypatch.setattr(synthetic_routes, "run_remediator_pass", first_call_blocks)
    monkeypatch.setattr(synthetic_routes, "asyncio", _AsyncioProxy(controlled_wait, clock))
    settings = Settings(
        environment="test",
        synthetic_remediator_deadline_seconds=0.2,
    )
    try:
        with caplog.at_level("WARNING"):
            assert asyncio.run(synthetic_routes._run_scheduled_remediator_pass(settings)) is None  # noqa: SLF001
        assert started.is_set()
        assert worker_names == ["synthetic-remediator_0"]

        # The request has returned, but the timed-out worker retains the slot
        # until it exits. A scheduler retry therefore cannot pile up another
        # blocked analytics reader on this process.
        assert asyncio.run(synthetic_routes._run_scheduled_remediator_pass(settings)) is None  # noqa: SLF001
        assert calls == 1
    finally:
        release.set()

    assert any(
        record.getMessage().startswith("synthetic.remediator_deadline_exceeded")
        for record in caplog.records
    )
    semaphore = synthetic_routes._OPERATION_SLOTS["remediate"]  # noqa: SLF001
    assert semaphore.acquire(timeout=_HANG_GUARD_SECONDS), (
        "remediator admission was not released after the worker exited"
    )
    semaphore.release()
    assert asyncio.run(synthetic_routes._run_scheduled_remediator_pass(settings)) == 0  # noqa: SLF001
    assert calls == 2
    assert semaphore.acquire(blocking=False)
    assert not semaphore.acquire(blocking=False)
    semaphore.release()


@pytest.mark.parametrize(
    ("path", "maximum"),
    [
        ("/v1/internal/synthetic/samples", 256),
        ("/v1/internal/synthetic/benchmark", 128),
    ],
)
def test_synthetic_ingest_rejects_oversized_item_batches_before_work(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    maximum: int,
) -> None:
    calls = 0

    def forbidden(_items: object) -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(synthetic_routes, "_record_probe_samples", forbidden)
    monkeypatch.setattr(synthetic_routes, "_record_benchmark_samples", forbidden)

    response = _client().post(
        path,
        headers=_headers(),
        json={"samples": [{}] * (maximum + 1)},
    )

    assert response.status_code == 400
    assert f"at most {maximum} items" in response.json()["error"]["message"]
    assert calls == 0


def test_synthetic_run_has_a_small_route_specific_cadence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "trusted_router.storage_rate_limits.utcnow",
        lambda: dt.datetime(2026, 8, 26, 20, 20, 30, tzinfo=dt.UTC),
    )

    async def immediate(
        _settings: Settings,
        _body: dict[str, object],
    ) -> dict[str, object]:
        return {"data": {"recorded": 0}}

    monkeypatch.setattr(synthetic_routes, "_run_and_record", immediate)
    client = _client()

    responses = [
        client.post("/v1/internal/synthetic/run", headers=_headers(), json={})
        for _ in range(3)
    ]

    assert [response.status_code for response in responses] == [200, 200, 429]
    assert responses[-1].headers["retry-after"]


def test_remediate_deadline_overrun_is_a_structured_202_not_a_500(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    clock: list[float],
) -> None:
    """QUILL-ROUTER-B7: an overrun answered 500 with an unhandled TimeoutError."""
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    running = 0
    max_running = 0
    calls = 0
    wait_calls = 0

    def blocking_pass(_settings: Settings) -> list[object]:
        nonlocal running, max_running, calls
        with lock:
            calls += 1
            first = calls == 1
            running += 1
            max_running = max(max_running, running)
        try:
            if first:
                started.set()
                assert release.wait(timeout=_HANG_GUARD_SECONDS)
            return ["decision"]
        finally:
            with lock:
                running -= 1

    async def controlled_wait(fs: Any, *, timeout: float | None = None, **kwargs: Any) -> Any:
        nonlocal wait_calls
        wait_calls += 1
        assert timeout == pytest.approx(0.2)
        if wait_calls == 1:
            assert await asyncio.to_thread(started.wait, _HANG_GUARD_SECONDS)
            clock[0] += timeout + 0.05  # What it took, not the limit it had.
            return set(), set(fs)
        return await asyncio.wait(fs, timeout=_HANG_GUARD_SECONDS, **kwargs)

    monkeypatch.setattr(synthetic_routes, "run_remediator_pass", blocking_pass)
    monkeypatch.setattr(synthetic_routes, "asyncio", _AsyncioProxy(controlled_wait, clock))
    try:
        with _client(synthetic_remediator_deadline_seconds=0.2) as client, caplog.at_level(
            "WARNING"
        ):
            overrun = client.post("/v1/internal/synthetic/remediate", headers=_headers())
            assert overrun.status_code == 202
            data = overrun.json()["data"]
            assert data["deadline_exceeded"] is True
            assert data["worker"] == "continuing"
            assert data["decisions"] is None
            assert data["consecutive_overruns"] == 1
            assert data["elapsed_seconds"] == pytest.approx(0.25)
            assert started.is_set()

            # The still-running worker owns the slot: the next tick is told a
            # pass is in progress instead of starting a second one.
            overlap = client.post("/v1/internal/synthetic/remediate", headers=_headers())
            assert overlap.status_code == 429
            assert overlap.json()["error"]["message"] == (
                "Synthetic operation is already in progress"
            )
            assert calls == 1

            release.set()
            semaphore = synthetic_routes._OPERATION_SLOTS["remediate"]  # noqa: SLF001
            assert semaphore.acquire(timeout=_HANG_GUARD_SECONDS)
            semaphore.release()
            synthetic_routes._OPERATION_RATE_LIMITS.reset()  # noqa: SLF001
            finished = client.post("/v1/internal/synthetic/remediate", headers=_headers())
            assert finished.status_code == 200
            assert finished.json() == {"data": {"decisions": 1}}
    finally:
        release.set()

    assert max_running == 1
    overrun_logs = [
        record
        for record in caplog.records
        if record.getMessage().startswith("synthetic.remediator_deadline_exceeded")
    ]
    # One expected overrun is a warning, never an ERROR (which reaches Sentry).
    assert [record.levelname for record in overrun_logs] == ["WARNING"]
    assert "worker=continuing consecutive=1" in overrun_logs[0].getMessage()


def test_remediator_overrun_releases_slot_when_worker_never_started(
    monkeypatch: pytest.MonkeyPatch,
    clock: list[float],
) -> None:
    calls = 0
    blocker_started = threading.Event()
    occupy = threading.Event()

    def hold_worker() -> None:
        blocker_started.set()
        assert occupy.wait(timeout=_HANG_GUARD_SECONDS)

    def counting_pass(_settings: Settings) -> list[object]:
        nonlocal calls
        calls += 1
        return []

    async def expire_immediately(fs: Any, *, timeout: float | None = None, **_kwargs: Any) -> Any:
        assert timeout == pytest.approx(0.1)
        clock[0] += timeout
        return set(), set(fs)

    monkeypatch.setattr(synthetic_routes, "run_remediator_pass", counting_pass)
    monkeypatch.setattr(synthetic_routes, "asyncio", _AsyncioProxy(expire_immediately, clock))
    # Occupy the single remediator worker thread so the pass stays queued.
    blocker = synthetic_routes._REMEDIATOR_EXECUTOR.submit(hold_worker)  # noqa: SLF001
    settings = Settings(environment="test", synthetic_remediator_deadline_seconds=0.1)
    try:
        assert blocker_started.wait(timeout=_HANG_GUARD_SECONDS)
        slot = synthetic_routes._HeldOperationSlot(  # noqa: SLF001
            synthetic_routes._admit_operation("remediate")  # noqa: SLF001
        )
        result = asyncio.run(
            synthetic_routes._run_remediator_with_deadline(settings, slot)  # noqa: SLF001
        )
    finally:
        occupy.set()
        blocker.result(timeout=_HANG_GUARD_SECONDS)

    assert isinstance(result, synthetic_routes.RemediatorOverrun)
    assert result.worker == "abandoned"
    # The executor is single-worker FIFO: a later sentinel runs only after any
    # uncancelled queued task, so completing it proves the pass never ran.
    synthetic_routes._REMEDIATOR_EXECUTOR.submit(lambda: None).result(timeout=_HANG_GUARD_SECONDS)  # noqa: SLF001
    assert calls == 0
    semaphore = synthetic_routes._OPERATION_SLOTS["remediate"]  # noqa: SLF001
    assert semaphore.acquire(blocking=False)
    semaphore.release()


def test_repeated_remediator_overruns_escalate_to_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    clock: list[float],
) -> None:
    state: dict[str, Any] = {"block": True, "started": None, "release": None}

    def slow_pass(_settings: Settings) -> list[object]:
        if state["block"]:
            started = state["started"]
            release = state["release"]
            assert started is not None and release is not None
            started.set()
            assert release.wait(timeout=_HANG_GUARD_SECONDS)
        return []

    async def controlled_wait(fs: Any, *, timeout: float | None = None, **kwargs: Any) -> Any:
        assert timeout == pytest.approx(0.05)
        if state["block"]:
            started = state["started"]
            assert started is not None
            assert await asyncio.to_thread(started.wait, _HANG_GUARD_SECONDS)
            clock[0] += timeout
            return set(), set(fs)
        return await asyncio.wait(fs, timeout=_HANG_GUARD_SECONDS, **kwargs)

    monkeypatch.setattr(synthetic_routes, "run_remediator_pass", slow_pass)
    monkeypatch.setattr(synthetic_routes, "asyncio", _AsyncioProxy(controlled_wait, clock))
    settings = Settings(environment="test", synthetic_remediator_deadline_seconds=0.05)
    semaphore = synthetic_routes._OPERATION_SLOTS["remediate"]  # noqa: SLF001

    def overrun_once() -> Any:
        assert semaphore.acquire(timeout=_HANG_GUARD_SECONDS)
        started, release = threading.Event(), threading.Event()
        state["started"], state["release"] = started, release
        slot = synthetic_routes._HeldOperationSlot(semaphore)  # noqa: SLF001
        try:
            return asyncio.run(
                synthetic_routes._run_remediator_with_deadline(settings, slot)  # noqa: SLF001
            )
        finally:
            release.set()

    with caplog.at_level("WARNING"):
        results = [overrun_once() for _ in range(3)]
    assert [r.consecutive for r in results] == [1, 2, 3]
    levels = [
        record.levelname
        for record in caplog.records
        if record.getMessage().startswith("synthetic.remediator_deadline_exceeded")
    ]
    assert levels == ["WARNING", "WARNING", "ERROR"]

    # A pass that finishes resets the run.
    state["block"] = False
    assert semaphore.acquire(timeout=_HANG_GUARD_SECONDS)
    slot = synthetic_routes._HeldOperationSlot(semaphore)  # noqa: SLF001
    assert asyncio.run(
        synthetic_routes._run_remediator_with_deadline(settings, slot)  # noqa: SLF001
    ) == 0
    assert synthetic_routes._note_remediator_overrun() == 1  # noqa: SLF001


def test_remediator_real_failure_still_surfaces_and_frees_the_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_pass(_settings: Settings) -> list[object]:
        raise RuntimeError("analytics schema drift")

    monkeypatch.setattr(synthetic_routes, "run_remediator_pass", broken_pass)
    with _client(raise_server_exceptions=False) as client:
        failed = client.post("/v1/internal/synthetic/remediate", headers=_headers())
        assert failed.status_code == 500

        monkeypatch.setattr(synthetic_routes, "run_remediator_pass", lambda _s: [])
        recovered = client.post("/v1/internal/synthetic/remediate", headers=_headers())
        assert recovered.status_code == 200
        assert recovered.json() == {"data": {"decisions": 0}}

    synthetic_routes._OPERATION_RATE_LIMITS.reset()  # noqa: SLF001
    monkeypatch.setattr(synthetic_routes, "run_remediator_pass", broken_pass)
    slot = synthetic_routes._HeldOperationSlot(  # noqa: SLF001
        synthetic_routes._admit_operation("remediate")  # noqa: SLF001
    )
    with pytest.raises(RuntimeError, match="schema drift"):
        asyncio.run(
            synthetic_routes._run_remediator_with_deadline(  # noqa: SLF001
                Settings(
                    environment="test",
                    synthetic_remediator_deadline_seconds=_HANG_GUARD_SECONDS,
                ),
                slot,
            )
        )


def test_a_run_cancelled_before_it_starts_frees_its_slot_and_is_no_failure(
    background_runs: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    async def never_started() -> dict[str, Any]:
        raise AssertionError("cancelled before its first line")

    async def scenario() -> None:
        free = threading.BoundedSemaphore(1)
        assert free.acquire(blocking=False)
        slot = synthetic_routes._HeldOperationSlot(free)  # noqa: SLF001
        task = asyncio.ensure_future(never_started())
        synthetic_routes._BACKGROUND_RUNS.add(task)  # noqa: SLF001
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        synthetic_routes._background_run_done(task, slot)  # noqa: SLF001
        assert free.acquire(blocking=False)
        assert task not in synthetic_routes._BACKGROUND_RUNS  # noqa: SLF001

    asyncio.run(scenario())
    assert "synthetic.background_run_failed" not in caplog.text
