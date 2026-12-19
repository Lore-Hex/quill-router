"""The Spanner transport watch: what it reports and what it changes.

The credentials here are fakes built on google-auth's own base classes, so
the refresh decisions under test (when a token is refreshed, on which thread,
and what happens after a failed attempt) are the library's, not a model of
them. Nothing in this file reaches a network: no RPC is sent, the channel is
never asked to connect, and no real credentials object is ever refreshed.
"""

from __future__ import annotations

import datetime
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import grpc
import pytest
from google.auth import _helpers, _refresh_worker, compute_engine
from google.auth import credentials as ga_credentials

from tests.real_time_free import GUARD, WaitRecorder, WatchingLock, family_logs, record_waits
from trusted_router import storage_gcp_transport_watch as watch

LOGGER = "trusted_router.storage_gcp_transport_watch"
URL = "https://spanner.googleapis.com/google.spanner.v1.Spanner/Commit"
PRIVATE_TEXT = "ya29.private-token from http://metadata.private"


class _RefreshControl:
    """One refresh behavior, shared by a credentials object and its copies."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.release.set()
        self.entered = threading.Event()
        self.thread_id: int | None = None
        self.error: Exception | None = None
        self.count = 0
        self.wait_failed = False
        self.owner_thread = threading.current_thread()
        self.waits: WaitRecorder | None = None


class _Credentials(ga_credentials.Scoped, ga_credentials.Credentials):
    """Scoped like the metadata-server credentials: a scoped copy is a new object."""

    def __init__(self, control: _RefreshControl, scopes: Any = None) -> None:
        super().__init__()
        self._control = control
        self._scopes = scopes

    @property
    def requires_scopes(self) -> bool:
        return False

    def with_scopes(self, scopes: Any, default_scopes: Any = None) -> _Credentials:
        return type(self)(self._control, scopes)

    def refresh(self, request: Any) -> None:
        control = self._control
        control.thread_id = threading.get_ident()
        control.entered.set()
        if control.waits is not None:
            with control.waits.unwatched():
                released = control.release.wait(GUARD)
        else:
            released = control.release.wait(GUARD)
        if not released:
            control.wait_failed = True
            raise AssertionError("the test never released the refresh")
        if control.error is not None:
            raise control.error
        control.count += 1
        self.token = f"token-{control.count}"
        self.expiry = _helpers.utcnow() + datetime.timedelta(hours=1)


class _Channel:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[Any, bool]] = []

    def subscribe(self, callback: Any, try_to_connect: bool = False) -> None:
        self.subscriptions.append((callback, try_to_connect))


def _database(credentials: Any, channel: Any = None) -> Any:
    transport = SimpleNamespace(grpc_channel=channel or _Channel())
    if credentials is not None:
        transport._credentials = credentials
    return SimpleNamespace(spanner_api=SimpleNamespace(transport=transport))


def _into_refresh_window(credentials: Any) -> None:
    """A token that is still valid, and due for refresh."""
    credentials.token = "token-old"  # noqa: S105
    credentials.expiry = _helpers.utcnow() + datetime.timedelta(minutes=2)


def _authorization(credentials: Any) -> str:
    headers: dict[str, str] = {}
    credentials.before_request(object(), "POST", URL, headers)
    return headers["authorization"]


def _messages(caplog: Any) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


class _LogWaiter(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self._cond = threading.Condition()
        self._messages: list[tuple[threading.Thread, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        with self._cond:
            self._messages.append((threading.current_thread(), record.getMessage()))
            self._cond.notify_all()

    def wait(self, prefix: str, *, thread: threading.Thread) -> str:
        def match() -> str | None:
            return next(
                (m for emitter, m in self._messages if emitter is thread and m.startswith(prefix)),
                None,
            )

        with self._cond:
            found = self._cond.wait_for(match, timeout=GUARD)
        assert found is not None, f"no log line starting {prefix!r} from {thread!r}: {self._messages}"
        return found


@pytest.fixture
def log_waiter() -> Any:
    target = logging.getLogger(LOGGER)
    handler = _LogWaiter()
    target.addHandler(handler)
    try:
        yield handler
    finally:
        target.removeHandler(handler)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@pytest.fixture
def clock(monkeypatch: Any) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(watch, "time", fake)
    return fake


_REAL_DATETIME = datetime.datetime
_REAL_GA_UTCNOW = _helpers.utcnow
# RefreshThread.start before any patch: kept once set, so a wrapper a thread
# fetched before a teardown still has it to call.
_REAL_REFRESH_START: Callable[[Any], None] | None = None
# Whether RefreshThread had a start of its own (else it inherits one, and the
# teardown deletes the patch rather than leaving a copy on the class).
_REFRESH_START_OWNED = False
_SCOPED_GA_LOCK = threading.Lock()
_SCOPED_GA_UTCNOW: dict[threading.Thread, Callable[[], datetime.datetime]] = {}
_SCOPED_GA_CHILDREN: dict[threading.Thread, set[threading.Thread]] = {}


def _dispatch_ga_utcnow() -> datetime.datetime:
    fn = _SCOPED_GA_UTCNOW.get(threading.current_thread())
    return fn() if fn is not None else _REAL_GA_UTCNOW()


def _wrap_refresh_start(self: Any) -> None:
    control = getattr(getattr(self, "_cred", None), "_control", None)
    with _SCOPED_GA_LOCK:
        if control is not None:
            fn = _SCOPED_GA_UTCNOW.get(control.owner_thread)
            if fn is not None:
                _SCOPED_GA_UTCNOW[self] = fn
                _SCOPED_GA_CHILDREN.setdefault(control.owner_thread, set()).add(self)
            waits = control.waits
            if waits is not None:
                waits.watch(self)
    if _REFRESH_START_OWNED:
        assert _REAL_REFRESH_START is not None
        _REAL_REFRESH_START(self)
    else:
        # Inherited: Thread.start as it is now, which a family may have
        # wrapped since the fixture.
        threading.Thread.start(self)


@pytest.fixture(autouse=True)
def frozen_utc(monkeypatch: Any) -> Iterator[datetime.datetime]:
    """Keep credential expiry checks and TTL logging on one frozen UTC clock
    for the calling test thread and its refresh workers only."""
    global _REAL_REFRESH_START, _REFRESH_START_OWNED
    fixed_utc = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)
    fixed_naive = fixed_utc.replace(tzinfo=None)
    owner = threading.current_thread()

    class _FrozenDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime.datetime:
            if threading.current_thread() not in _SCOPED_GA_UTCNOW:
                return _REAL_DATETIME.now(tz)
            return fixed_utc.astimezone(tz) if tz is not None else fixed_naive

    with _SCOPED_GA_LOCK:
        if not _SCOPED_GA_UTCNOW:
            assert _helpers.utcnow is _REAL_GA_UTCNOW, (
                f"_helpers.utcnow already replaced: {_helpers.utcnow!r}"
            )
            current = _refresh_worker.RefreshThread.start
            assert current is not _wrap_refresh_start, "RefreshThread.start is still patched"
            if _REAL_REFRESH_START is None:
                _REAL_REFRESH_START = current
            _REFRESH_START_OWNED = "start" in _refresh_worker.RefreshThread.__dict__
            _helpers.utcnow = _dispatch_ga_utcnow
            _refresh_worker.RefreshThread.start = _wrap_refresh_start
        _SCOPED_GA_UTCNOW[owner] = lambda: fixed_naive
        _SCOPED_GA_CHILDREN[owner] = set()
    monkeypatch.setattr(
        watch,
        "datetime",
        SimpleNamespace(**{**vars(datetime), "datetime": _FrozenDateTime}),
    )
    try:
        yield fixed_utc
    finally:
        with _SCOPED_GA_LOCK:
            _SCOPED_GA_UTCNOW.pop(owner, None)
            for child in _SCOPED_GA_CHILDREN.pop(owner, ()):
                _SCOPED_GA_UTCNOW.pop(child, None)
            if not _SCOPED_GA_UTCNOW:
                _helpers.utcnow = _REAL_GA_UTCNOW
                refresh_class = _refresh_worker.RefreshThread
                if refresh_class.__dict__.get("start") is _wrap_refresh_start:
                    if _REFRESH_START_OWNED:
                        refresh_class.start = _REAL_REFRESH_START
                    else:
                        del refresh_class.start


def _start_on_frozen_clock(target: Callable[[], None]) -> threading.Thread:
    """Start target on a thread that reads the calling test's frozen UTC, as
    the test thread and its refresh workers do."""
    owner = threading.current_thread()
    thread = threading.Thread(target=target, daemon=True)
    with _SCOPED_GA_LOCK:
        _SCOPED_GA_UTCNOW[thread] = _SCOPED_GA_UTCNOW[owner]
        _SCOPED_GA_CHILDREN[owner].add(thread)
    thread.start()
    return thread


def _join_refresh_worker(credentials: Any, *, failed: type[Exception] | None = None) -> None:
    """Join the refresh thread, and check how it ended: google-auth keeps what
    its refresh raised for the next request, so a join says nothing of it."""
    worker = getattr(getattr(credentials, "_refresh_worker", None), "_worker", None)
    if worker is not None:
        worker.join(timeout=GUARD)
        assert not worker.is_alive()
        error = worker._error_info
        if failed is None:
            assert error is None, f"the refresh thread ended with {error!r}"
        else:
            assert isinstance(error, failed)


def test_default_refresh_holds_the_request_behind_it() -> None:
    """The behavior the watch changes, shown without it."""
    control = _RefreshControl()
    credentials = _Credentials(control)
    _into_refresh_window(credentials)
    control.release.clear()
    done = threading.Event()
    seen: list[str] = []
    errors: list[BaseException] = []

    def call() -> None:
        try:
            seen.append(_authorization(credentials))
        except BaseException as exc:  # noqa: BLE001 - asserted on the test thread
            errors.append(exc)
        finally:
            done.set()

    thread = _start_on_frozen_clock(call)

    try:
        assert control.entered.wait(GUARD)
        assert control.thread_id == thread.ident
        assert not done.is_set()
    finally:
        control.release.set()
        thread.join(timeout=GUARD)
    assert not thread.is_alive()
    assert done.is_set()
    assert errors == []
    assert not control.wait_failed
    assert seen == ["Bearer token-1"]


def test_watched_request_does_not_wait_for_the_refresh(
    caplog: Any, log_waiter: _LogWaiter, clock: _Clock
) -> None:
    del clock
    control = _RefreshControl()
    credentials = _Credentials(control)
    with caplog.at_level(logging.INFO, logger=LOGGER), record_waits() as waits:
        watch.watch_spanner_transport(_database(credentials))
        credentials._refresh_worker._lock = WatchingLock(credentials._refresh_worker._lock)
        credentials.refresh._quick._lock = WatchingLock(credentials.refresh._quick._lock)  # type: ignore[attr-defined]
        credentials.refresh._failures._lock = WatchingLock(credentials.refresh._failures._lock)  # type: ignore[attr-defined]
        _into_refresh_window(credentials)
        control.release.clear()
        with _SCOPED_GA_LOCK:
            control.waits = waits
        try:
            # Returns with the token it has while the refresh is still held.
            assert _authorization(credentials) == "Bearer token-old"
            worker = credentials._refresh_worker._worker
            assert worker is not None
            with waits.unwatched():
                assert control.entered.wait(GUARD)
            assert control.count == 0

            control.release.set()
            with waits.unwatched():
                refreshed = log_waiter.wait("spanner credential refresh ok", thread=worker)
        finally:
            control.release.set()
            with waits.unwatched():
                _join_refresh_worker(credentials)
            with _SCOPED_GA_LOCK:
                control.waits = None

    assert waits.waits == []
    assert sum(waits.waits) == 0

    assert not control.wait_failed
    assert " inline=False " in refreshed
    assert " ttl_s=3600 " in refreshed
    assert refreshed.endswith(" client=primary")
    assert _authorization(credentials) == "Bearer token-1"
    assert control.count == 1
    assert "spanner credential refresh watched client=primary kind=_Credentials" in _messages(
        caplog
    )


def test_first_token_is_fetched_inline_and_said_so(
    caplog: Any, log_waiter: _LogWaiter, clock: _Clock
) -> None:
    del clock
    credentials = _Credentials(_RefreshControl())
    with caplog.at_level(logging.INFO, logger=LOGGER):
        watch.watch_spanner_transport(_database(credentials), name="other")
        assert _authorization(credentials) == "Bearer token-1"

    line = log_waiter.wait("spanner credential refresh ok", thread=threading.current_thread())
    assert " inline=True " in line
    assert line.endswith(" client=other")


def test_failed_background_refresh_falls_back_to_inline(
    caplog: Any, log_waiter: _LogWaiter, clock: _Clock
) -> None:
    """google-auth's own fallback: after one failed attempt, today's behavior."""
    del clock
    control = _RefreshControl()
    control.error = RuntimeError(PRIVATE_TEXT)
    credentials = _Credentials(control)
    with (
        family_logs(caplog.handler),
        caplog.at_level(logging.INFO, logger=LOGGER),
        record_waits() as waits,
    ):
        watch.watch_spanner_transport(_database(credentials))
        _into_refresh_window(credentials)
        with _SCOPED_GA_LOCK:
            control.waits = waits
        try:
            assert _authorization(credentials) == "Bearer token-old"
            worker = credentials._refresh_worker._worker
            assert worker is not None
            with waits.unwatched():
                failed = log_waiter.wait("spanner credential refresh failed", thread=worker)
                worker.join(GUARD)
            assert not worker.is_alive()
            with pytest.raises(RuntimeError, match=re.escape(PRIVATE_TEXT)):
                _authorization(credentials)
        finally:
            control.release.set()
            with waits.unwatched():
                _join_refresh_worker(credentials, failed=RuntimeError)
            with _SCOPED_GA_LOCK:
                control.waits = None
        # Read here: once the family closes, another thread's lines come too.
        ours = [record for record in caplog.records if record.name == LOGGER]

    assert waits.waits == []
    assert sum(waits.waits) == 0

    assert not control.wait_failed

    assert " error_class=RuntimeError " in failed
    assert " inline=False " in failed
    assert " suppressed=0 " in failed
    assert failed in [record.getMessage() for record in ours], "the refresh thread's own line is among those checked"
    assert all(record.exc_info is None and record.stack_info is None for record in ours)
    assert all("private" not in record.getMessage() for record in ours)


def test_refresh_failures_are_reported_every_few_seconds_with_a_count(
    caplog: Any, clock: _Clock
) -> None:
    def refresh(_request: Any) -> None:
        clock.now += 30.0
        raise TimeoutError(PRIVATE_TEXT)

    timed = watch._TimedRefresh(SimpleNamespace(expiry=None), refresh, "primary")

    def fail() -> None:
        with pytest.raises(TimeoutError):
            timed(object())

    with caplog.at_level(logging.INFO, logger=LOGGER):
        fail()
        clock.now -= 29.0  # two more that ended inside the interval
        fail()
        clock.now -= 30.0
        fail()
        clock.now += 5.0
        fail()
        clock.now += 5.0  # the count starts again with each line
        fail()

    assert watch.LOG_INTERVAL_SECONDS == 5.0
    assert _messages(caplog) == [
        "spanner credential refresh failed error_class=TimeoutError elapsed_ms=30000 "
        "inline=True suppressed=0 client=primary",
        "spanner credential refresh failed error_class=TimeoutError elapsed_ms=30000 "
        "inline=True suppressed=2 client=primary",
        "spanner credential refresh failed error_class=TimeoutError elapsed_ms=30000 "
        "inline=True suppressed=0 client=primary",
    ]
    assert all(record.levelno == logging.WARNING for record in caplog.records)
    assert "private" not in caplog.text


def test_quick_refreshes_are_throttled_and_a_slow_one_never_is(caplog: Any, clock: _Clock) -> None:
    """A token that comes back inside its refresh window refreshes on every RPC."""
    took = [0.01, 0.01, 0.01, 2.0, 0.01]

    def refresh(_request: Any) -> None:
        clock.now += took.pop(0)

    timed = watch._TimedRefresh(SimpleNamespace(expiry=None), refresh, "primary")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        timed(object())
        timed(object())
        timed(object())
        timed(object())  # slow, inside the interval
        clock.now += 5.0
        timed(object())

    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (
            logging.INFO,
            "spanner credential refresh ok elapsed_ms=10 inline=True ttl_s=-1 "
            "suppressed=0 client=primary",
        ),
        (
            logging.WARNING,
            "spanner credential refresh ok elapsed_ms=2000 inline=True ttl_s=-1 "
            "suppressed=0 client=primary",
        ),
        (
            logging.INFO,
            "spanner credential refresh ok elapsed_ms=10 inline=True ttl_s=-1 "
            "suppressed=2 client=primary",
        ),
    ]


def test_broken_telemetry_changes_nothing_about_the_refresh(caplog: Any, monkeypatch: Any) -> None:
    """Only the refresh's own outcome reaches the RPC that asked for it."""

    def broken() -> bool:
        raise RuntimeError(PRIVATE_TEXT)

    monkeypatch.setattr(watch, "_inline", broken)
    control = _RefreshControl()
    credentials = _Credentials(control)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        watch.watch_spanner_transport(_database(credentials))
        assert _authorization(credentials) == "Bearer token-1"

        control.error = TimeoutError("the refresh's own error")
        credentials.expiry = _helpers.utcnow() - datetime.timedelta(seconds=1)
        with pytest.raises(TimeoutError, match="the refresh's own error"):
            _authorization(credentials)

    assert control.count == 1
    assert not [m for m in _messages(caplog) if m.startswith("spanner credential refresh ok")]
    assert not [m for m in _messages(caplog) if "failed" in m]
    assert "private" not in caplog.text


def test_slow_refresh_is_a_warning_and_a_quick_one_is_not(caplog: Any, clock: _Clock) -> None:
    took = [0.25, watch.SLOW_REFRESH_SECONDS]

    def refresh(_request: Any) -> None:
        clock.now += took.pop(0)

    timed = watch._TimedRefresh(SimpleNamespace(expiry=None), refresh, "primary")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        timed(object())
        timed(object())

    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (
            logging.INFO,
            "spanner credential refresh ok elapsed_ms=250 inline=True ttl_s=-1 "
            "suppressed=0 client=primary",
        ),
        (
            logging.WARNING,
            "spanner credential refresh ok elapsed_ms=1000 inline=True ttl_s=-1 "
            "suppressed=0 client=primary",
        ),
    ]


def test_channel_transitions_are_logged_with_the_time_in_the_previous_state(
    caplog: Any, clock: _Clock
) -> None:
    channel = _Channel()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        watch.watch_spanner_transport(_database(None, channel))
        ((on_state, try_to_connect),) = channel.subscriptions
        # Observing must not dial an idle channel.
        assert try_to_connect is False

        on_state(grpc.ChannelConnectivity.IDLE)
        clock.now += 0.5
        on_state(grpc.ChannelConnectivity.CONNECTING)
        clock.now += 0.02
        on_state(grpc.ChannelConnectivity.READY)
        clock.now += 2100.0
        on_state(grpc.ChannelConnectivity.READY)  # repeats are not transitions
        clock.now += 20.0
        on_state(grpc.ChannelConnectivity.TRANSIENT_FAILURE)

    states = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.getMessage().startswith("spanner channel")
    ]
    assert states == [
        (logging.INFO, "spanner channel state=IDLE previous=none previous_ms=0 client=primary"),
        (
            logging.INFO,
            "spanner channel state=CONNECTING previous=IDLE previous_ms=500 client=primary",
        ),
        (
            logging.INFO,
            "spanner channel state=READY previous=CONNECTING previous_ms=20 client=primary",
        ),
        (
            logging.WARNING,
            "spanner channel state=TRANSIENT_FAILURE previous=READY previous_ms=2120000 "
            "client=primary",
        ),
    ]


def test_transport_without_credentials_still_has_its_channel_watched(caplog: Any) -> None:
    """The emulator's transport is built on a caller's channel, with no credentials."""
    channel = _Channel()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        watch.watch_spanner_transport(_database(None, channel))

    assert len(channel.subscriptions) == 1
    assert _messages(caplog) == ["spanner credential refresh unwatched client=primary"]


def test_watching_twice_wraps_and_subscribes_once() -> None:
    channel = _Channel()
    credentials = _Credentials(_RefreshControl())
    database = _database(credentials, channel)

    watch.watch_spanner_transport(database)
    wrapped = credentials.refresh
    watch.watch_spanner_transport(database)

    assert credentials.refresh is wrapped
    assert len(channel.subscriptions) == 1


def test_unreadable_transport_is_reported_and_never_raises(caplog: Any) -> None:
    class Unreadable:
        @property
        def spanner_api(self) -> Any:
            raise RuntimeError(PRIVATE_TEXT)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        watch.watch_spanner_transport(Unreadable())
        watch.watch_spanner_transport(object())

    assert _messages(caplog) == [
        "spanner transport watch unavailable client=primary error_class=RuntimeError",
        "spanner transport watch unavailable client=primary error_class=AttributeError",
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert "private" not in caplog.text


@pytest.fixture
def real_database(monkeypatch: Any) -> Any:
    """A real SDK database on real gRPC, signed by whatever credentials it is given."""
    from google.cloud import spanner

    monkeypatch.delenv("SPANNER_EMULATOR_HOST", raising=False)
    transports: list[Any] = []

    def build(credentials: Any) -> Any:
        client = spanner.Client(
            project="project", credentials=credentials, disable_builtin_metrics=True
        )
        database = client.instance("instance").database("database")
        transports.append(database.spanner_api.transport)
        return database

    yield build
    for transport in transports:
        transport.close()


def test_watch_reaches_the_credentials_the_sdk_channel_signs_with(
    real_database: Any,
    caplog: Any,
    log_waiter: _LogWaiter,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK signs with a scoped copy of the client's credentials.

    Setting the refresh mode on the object handed to ``spanner.Client`` would
    change nothing, which is why the watch works on the transport.
    """
    del clock
    control = _RefreshControl()
    given = _Credentials(control)
    database = real_database(given)
    signing = database.spanner_api.transport._credentials
    assert signing is not given
    channel = database.spanner_api.transport.grpc_channel
    original_subscribe = channel.subscribe
    channel_threads: list[threading.Thread] = []
    channel_waits: list[float] = []
    channel_ready = threading.Event()
    subscribed: list[Any] = []

    def recording_subscribe(callback: Any, try_to_connect: bool = False) -> None:
        def wrapped(connectivity: Any) -> None:
            channel_threads.append(threading.current_thread())
            channel_ready.set()
            # gRPC's own thread, on a clock of its own: the state is told at
            # once, with no timed wait on the way.
            with record_waits() as own:
                callback(connectivity)
            channel_waits.extend(own.waits)

        subscribed.append(wrapped)
        original_subscribe(wrapped, try_to_connect=try_to_connect)

    monkeypatch.setattr(channel, "subscribe", recording_subscribe)

    with caplog.at_level(logging.INFO, logger=LOGGER), record_waits() as waits:
        watch.watch_spanner_transport(database)
        _into_refresh_window(signing)
        control.release.clear()
        with _SCOPED_GA_LOCK:
            control.waits = waits
        try:
            assert _authorization(signing) == "Bearer token-old"
            worker = signing._refresh_worker._worker
            assert worker is not None
            with waits.unwatched():
                assert control.entered.wait(GUARD)
            control.release.set()
            with waits.unwatched():
                log_waiter.wait("spanner credential refresh ok", thread=worker)
                # A real channel reports where it is as soon as it is observed,
                # and observing it does not make it connect.
                assert channel_ready.wait(GUARD)
                idle = log_waiter.wait("spanner channel state=", thread=channel_threads[0])
        finally:
            control.release.set()
            for callback in subscribed:
                channel.unsubscribe(callback)
            with waits.unwatched():
                _join_refresh_worker(signing)
                # With nothing subscribed no later state is told, so these
                # are all the threads that told one.
                for thread in channel_threads:
                    thread.join(GUARD)
                    assert not thread.is_alive()
            with _SCOPED_GA_LOCK:
                control.waits = None

    # Neither the caller, the refresh worker nor the channel waited on a timer.
    assert waits.waits == []
    assert channel_waits == []
    assert not control.wait_failed
    assert idle == "spanner channel state=IDLE previous=none previous_ms=0 client=primary"
    assert control.count == 1


def test_watch_sets_non_blocking_refresh_on_metadata_server_credentials(
    real_database: Any,
) -> None:
    """Production's credential class, through the SDK's own copy. Never refreshed."""
    database = real_database(compute_engine.Credentials(universe_domain="googleapis.com"))
    signing = database.spanner_api.transport._credentials
    assert isinstance(signing, compute_engine.Credentials)
    assert signing._use_non_blocking_refresh is False

    watch.watch_spanner_transport(database)

    assert signing._use_non_blocking_refresh is True
    assert isinstance(signing.refresh, watch._TimedRefresh)
