"""The analytics mirror must be invisible to the request path.

`record_provider_benchmark` runs on the gateway settle path, which a customer
is paying for and waiting on. Every test here is really one assertion: nothing
about ClickHouse — being slow, full, broken, or absent — may change what that
path does.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from tests.real_time_free import (
    GUARD,
    WaitRecorder,
    WakeableQueue,
    WatchingLock,
    family_failures,
    record_waits,
)
from trusted_router import analytics_sink
from trusted_router.analytics_sink import (
    ClickHouseAnalyticsSink,
    NullAnalyticsSink,
    _optional_int,
    _row_from_sample,
    create_analytics_sink,
)
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.types import UsageType

# Not a credential — the sink never connects in these tests (the transport is
# injected). Named rather than inlined so the linter does not read a literal
# password assignment at five call sites.
_UNUSED_URL = "http://unused"
_UNUSED_USER = "u"
_UNUSED_PASSWORD = "p"  # noqa: S105 - placeholder for an injected transport


@pytest.fixture(autouse=True)
def worker_failures_fail_the_test() -> Iterator[None]:
    """What ends a worker of the test's fails the test, not only warns."""
    with family_failures():
        yield


def _sample(**overrides: object) -> ProviderBenchmarkSample:
    kwargs: dict[str, object] = {
        "id": "s1",
        "model": "acme/m1",
        "provider": "acme",
        "provider_name": "Acme",
        "status": "success",
        "usage_type": UsageType.CREDITS,
        "streamed": True,
        "source": "synthetic",
    }
    kwargs.update(overrides)
    return ProviderBenchmarkSample(**kwargs)  # type: ignore[arg-type]


def _make_sink(
    monkeypatch: pytest.MonkeyPatch,
    *,
    waits: WaitRecorder | None = None,
    **kwargs: Any,
) -> tuple[ClickHouseAnalyticsSink, WakeableQueue]:
    created: list[WakeableQueue] = []

    def build_queue(maxsize: int = 0) -> WakeableQueue:
        q = WakeableQueue(maxsize=maxsize)
        created.append(q)
        return q

    monkeypatch.setattr(
        analytics_sink,
        "queue",
        SimpleNamespace(Queue=build_queue, Empty=queue.Empty, Full=queue.Full),
    )
    if waits is not None:
        real_thread = threading.Thread

        def watched_thread(*args: Any, **t_kwargs: Any) -> threading.Thread:
            thread = real_thread(*args, **t_kwargs)
            waits.watch(thread)
            return thread

        monkeypatch.setattr(
            analytics_sink,
            "threading",
            SimpleNamespace(**{**vars(threading), "Thread": watched_thread}),
        )
    sink = ClickHouseAnalyticsSink(
        url=_UNUSED_URL, user=_UNUSED_USER, password=_UNUSED_PASSWORD, **kwargs
    )
    sink._counts_lock = WatchingLock(sink._counts_lock)  # type: ignore[assignment]
    (q,) = created
    return sink, q


def _close_sink(sink: ClickHouseAnalyticsSink, q: WakeableQueue) -> None:
    sink._stop.set()
    q.close()
    sink.close()
    sink._worker.join(timeout=GUARD)
    assert not sink._worker.is_alive()


# --------------------------------------------------------------------------
# Default is off
# --------------------------------------------------------------------------


def test_sink_defaults_to_noop_without_a_url() -> None:
    """No configuration must mean no background thread and no network.

    Importing or booting the app in a test, a CLI, or a non-GCP deployment
    should not start an analytics worker.
    """

    class _Settings:
        clickhouse_url = ""

    assert isinstance(create_analytics_sink(_Settings()), NullAnalyticsSink)


def test_null_sink_accepts_anything_silently() -> None:
    sink = NullAnalyticsSink()
    sink.record_benchmark_sample(_sample())
    sink.record_benchmark_sample(None)
    assert sink.stats()["written"] == 0


# --------------------------------------------------------------------------
# The request path is never blocked or broken
# --------------------------------------------------------------------------


def test_enqueue_returns_immediately_even_when_the_transport_hangs() -> None:
    """A hung ClickHouse must not stall settle.

    The worker is blocked for the whole test; the producer still returns.
    """
    entered = threading.Event()
    release = threading.Event()
    worker_errors: list[str] = []

    with record_waits() as waits, pytest.MonkeyPatch.context() as mp:

        def hanging_transport(_payload: bytes) -> None:
            entered.set()
            with waits.unwatched():
                if not release.wait(timeout=GUARD):
                    worker_errors.append("hanging transport wait timed out")

        sink, q = _make_sink(mp, waits=waits, transport=hanging_transport)
        try:
            sink.record_benchmark_sample(_sample())
            with waits.unwatched():
                assert entered.wait(timeout=GUARD)
            for _ in range(49):
                sink.record_benchmark_sample(_sample())
            assert not release.is_set()
        finally:
            release.set()
            with waits.unwatched():
                _close_sink(sink, q)
    assert waits.waits == []
    assert sum(waits.waits) == 0
    assert worker_errors == []


def test_transport_failure_never_propagates() -> None:
    """ClickHouse being down is not an error the settle path can see."""
    called = threading.Event()

    def broken_transport(_payload: bytes) -> None:
        q.idle.clear()
        called.set()
        raise RuntimeError("clickhouse is down")

    with record_waits() as waits, pytest.MonkeyPatch.context() as mp:
        sink, q = _make_sink(mp, waits=waits, transport=broken_transport)
        try:
            sink.record_benchmark_sample(_sample())  # must not raise
            with waits.unwatched():
                assert called.wait(timeout=GUARD)
                assert q.idle.wait(timeout=GUARD)
            assert sink.stats()["failed"] == 1
            assert q.timeouts[0] == 2.0
        finally:
            with waits.unwatched():
                _close_sink(sink, q)
    assert waits.waits == []
    assert sum(waits.waits) == 0


def test_full_queue_drops_rather_than_blocking() -> None:
    """Bounded by design: analytics loss beats unbounded memory growth.

    With the worker wedged and a queue of 2, the third row is dropped and
    counted rather than queued forever.
    """
    entered = threading.Event()
    release = threading.Event()
    worker_errors: list[str] = []

    with record_waits() as waits, pytest.MonkeyPatch.context() as mp:

        def hanging_transport(_payload: bytes) -> None:
            entered.set()
            with waits.unwatched():
                if not release.wait(timeout=GUARD):
                    worker_errors.append("hanging transport wait timed out")

        sink, q = _make_sink(mp, waits=waits, queue_size=2, transport=hanging_transport)
        try:
            sink.record_benchmark_sample(_sample())
            with waits.unwatched():
                assert entered.wait(timeout=GUARD)
            for _ in range(49):
                sink.record_benchmark_sample(_sample())
            assert sink.stats()["dropped"] == 47
        finally:
            release.set()
            with waits.unwatched():
                _close_sink(sink, q)
    assert waits.waits == []
    assert sum(waits.waits) == 0
    assert worker_errors == []


def test_a_malformed_row_is_counted_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unencodable sample must not break the settle path either."""
    sink, q = _make_sink(monkeypatch, transport=lambda _p: None)
    try:
        sink.record_benchmark_sample(object())  # not a dataclass or mapping
        assert sink.stats()["failed"] >= 1
    finally:
        _close_sink(sink, q)


# --------------------------------------------------------------------------
# Batching
# --------------------------------------------------------------------------


def test_rows_are_batched_not_one_insert_each() -> None:
    """One INSERT per row is a ClickHouse anti-pattern — each creates a part.

    Asserts the worker coalesces: far fewer transport calls than rows.
    """
    payloads: list[bytes] = []
    lock = threading.Lock()
    first_entered = threading.Event()
    release_first = threading.Event()
    all_sent = threading.Event()
    sent_rows = 0
    worker_errors: list[str] = []

    with record_waits() as waits, pytest.MonkeyPatch.context() as mp:

        def recording_transport(payload: bytes) -> None:
            nonlocal sent_rows
            rows = len(payload.decode().splitlines())
            with lock:
                payloads.append(payload)
                sent_rows += rows
                is_first = len(payloads) == 1
                done = sent_rows == 200
            if is_first:
                first_entered.set()
                with waits.unwatched():
                    if not release_first.wait(timeout=GUARD):
                        worker_errors.append("first batch release wait timed out")
            if done:
                q.idle.clear()
                all_sent.set()

        sink, q = _make_sink(mp, waits=waits, transport=recording_transport)
        try:
            sink.record_benchmark_sample(_sample(id="s0"))
            with waits.unwatched():
                assert first_entered.wait(timeout=GUARD)
            for index in range(1, 200):
                sink.record_benchmark_sample(_sample(id=f"s{index}"))
            release_first.set()
            with waits.unwatched():
                assert all_sent.wait(timeout=GUARD)
                assert q.idle.wait(timeout=GUARD)
            assert sink.stats()["written"] == 200
            with lock:
                calls = len(payloads)
                total_rows = sum(len(p.decode().splitlines()) for p in payloads)
            assert total_rows == 200, f"expected every row written, got {total_rows}"
            assert calls < 200, f"rows were not batched: {calls} inserts for 200 rows"
            assert calls == 2
            assert q.timeouts[0] == 2.0
        finally:
            release_first.set()
            with waits.unwatched():
                _close_sink(sink, q)
    assert waits.waits == []
    assert sum(waits.waits) == 0
    assert worker_errors == []


# --------------------------------------------------------------------------
# Row encoding matches the schema and the proof harness
# --------------------------------------------------------------------------


def test_row_shape_matches_the_clickhouse_columns() -> None:
    row = _row_from_sample(_sample())
    assert row["id"] == "s1"
    assert row["provider"] == "acme"
    assert row["streamed"] == 1  # UInt8, not a bool
    assert isinstance(row["usage_type"], str)  # enum stringified
    # DateTime64(3) text format, not ISO-8601.
    assert "T" not in row["created_at"] and row["created_at"].count("-") == 2


def test_error_status_normalisation_matches_the_proof_harness() -> None:
    """A string "429" must coerce the same way on both paths.

    The differential proof found that Python's `not in {429}` and ClickHouse's
    UInt16 column disagree unless normalisation is shared, which would make
    dual-write rows silently differ from the Bigtable original.
    """
    assert _optional_int("429") == 429
    assert _optional_int(429) == 429
    assert _optional_int(None) is None
    assert _optional_int("") is None
    assert _optional_int("not-a-status") is None
