"""Spanner channel failover: when it moves traffic, and when it must not.

The unit tests drive a FailoverChannel over fake channels with a fake clock
and run each probe round inline. The local-server tests use real gRPC on
127.0.0.1: a server that answers no call on one chosen connection while the
connection stays open, which is the shape of the November 10 and 12 stalls.
Its calls there end as a deadline ends them, DEADLINE_EXCEEDED, but at once:
no test waits for real time to pass, and none has a deadline it could miss.
The SDK tests build a real google-cloud-spanner client offline: its lanes are
fakes that answer like Spanner, or real channels that are never asked to
connect. Nothing in this file leaves the machine.
"""

from __future__ import annotations

import dataclasses
import functools
import gc
import logging
import queue
import threading
from collections.abc import Callable, Iterator
from concurrent import futures
from types import FunctionType, ModuleType, SimpleNamespace
from typing import Any

import grpc
import pytest

from trusted_router import storage_gcp_channel_failover as failover
from trusted_router.storage_gcp_channel_failover import (
    CHECK_INTERVAL_SECONDS,
    FAILOVER_INTERVAL_SECONDS,
    OWN_CONNECTION,
    PROBE_INTERVAL_SECONDS,
    PROBE_TIMEOUT_SECONDS,
    RETIRE_AFTER_SECONDS,
    STALL_SECONDS,
    ChannelProbe,
    FailoverChannel,
)

LOGGER = "trusted_router.storage_gcp_channel_failover"
PRIVATE_TEXT = "ya29.private-token from https://spanner.private:443"
EXECUTE_SQL = "/google.spanner.v1.Spanner/ExecuteSql"
STREAMING_SQL = "/google.spanner.v1.Spanner/ExecuteStreamingSql"
PROBE = ChannelProbe(method="/probe", request=b"probe")
OK = grpc.StatusCode.OK
DEADLINE = grpc.StatusCode.DEADLINE_EXCEEDED
NOT_FOUND = grpc.StatusCode.NOT_FOUND
# Seconds of real time that no passing test comes near.
GUARD = 120.0
# A request whose call is given no time.
NO_TIME = b"no time"


class _Call(grpc.RpcError, grpc.Call, grpc.Future):
    """A call as gRPC hands it back: response or status, and done callbacks."""

    def __init__(self, code: Any = OK, response: Any = None) -> None:
        self._code = code
        self._response = response
        self._callbacks: list[Callable[[Any], None]] = []
        self.timeout: Any = None
        self.now: Callable[[], float] = lambda: 0.0
        self.sent_at = 0.0

    def finish(self, code: Any, response: Any = None) -> None:
        self._code, self._response = code, response
        for callback in self._callbacks:
            callback(self)

    # grpc.Future
    def result(self, timeout: Any = None) -> Any:
        if self._code is None:
            raise grpc.FutureTimeoutError()
        if self._code != OK:
            raise self
        return self._response

    def exception(self, timeout: Any = None) -> Any:
        return None if self._code == OK else self

    def traceback(self, timeout: Any = None) -> Any:
        return None

    def add_done_callback(self, fn: Callable[[Any], None]) -> None:
        if self._code is None:
            self._callbacks.append(fn)
        else:
            fn(self)

    def cancel(self) -> bool:
        if self._code is None:
            self.finish(grpc.StatusCode.CANCELLED)
        return True

    def cancelled(self) -> bool:
        return self._code == grpc.StatusCode.CANCELLED

    def running(self) -> bool:
        return self._code is None

    def done(self) -> bool:
        return self._code is not None

    # grpc.Call
    def code(self) -> Any:
        return self._code

    def details(self) -> str:
        return PRIVATE_TEXT

    def initial_metadata(self) -> Any:
        return ()

    def trailing_metadata(self) -> Any:
        return ()

    def is_active(self) -> bool:
        return self._code is None

    def time_remaining(self) -> Any:
        # As in gRPC: None for a call sent without a deadline, whatever ended it.
        if self.timeout is None:
            return None
        if self._code == DEADLINE:
            return 0.0
        return max(0.0, self.sent_at + self.timeout - self.now())

    def add_callback(self, callback: Any) -> bool:
        return False


class _Callable:
    def __init__(self, channel: _Channel, method: str, streaming: bool) -> None:
        self._channel = channel
        self._method = method
        self._streaming = streaming

    def _send(self, request: Any, timeout: Any = None, metadata: Any = None, **_: Any) -> _Call:
        self._channel.sent.append((self._method, request, timeout))
        self._channel.metadata.append(metadata)
        sent_at = self._channel.now()
        call = self._channel.reply(self._method, request)
        call.timeout, call.sent_at, call.now = timeout, sent_at, self._channel.now
        return call

    def __call__(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        call = self._send(request, *args, **kwargs)
        return call if self._streaming else call.result()

    def with_call(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        call = self._send(request, *args, **kwargs)
        return call.result(), call

    def future(self, request: Any, *args: Any, **kwargs: Any) -> _Call:
        return self._send(request, *args, **kwargs)


class _Channel:
    """One real channel's worth of behavior; ``reply`` decides each answer."""

    def __init__(self, name: str, now: Callable[[], float] = lambda: 0.0) -> None:
        self.name = name
        self.now = now
        self.sent: list[tuple[str, Any, Any]] = []
        self.metadata: list[Any] = []
        self.subscribed: list[tuple[Any, bool]] = []
        self.closed = False
        self.reply: Callable[[str, Any], _Call] = lambda method, request: _Call(OK, method)

    def unary_unary(self, method: str, *_args: Any, **_kwargs: Any) -> _Callable:
        return _Callable(self, method, streaming=False)

    def unary_stream(self, method: str, *_args: Any, **_kwargs: Any) -> _Callable:
        return _Callable(self, method, streaming=True)

    def subscribe(self, callback: Any, try_to_connect: bool = False) -> None:
        self.subscribed.append((callback, try_to_connect))

    def unsubscribe(self, callback: Any) -> None:
        self.subscribed = [s for s in self.subscribed if s[0] != callback]

    def close(self) -> None:
        self.closed = True

    def calls(self, method: str = EXECUTE_SQL) -> int:
        return sum(1 for sent, _request, _timeout in self.sent if sent == method)


def _silent(_method: str, _request: Any) -> _Call:
    return _Call(DEADLINE)


def _answers_probe(method: str, request: Any) -> _Call:
    return _Call(NOT_FOUND) if method == PROBE.method else _Call(OK, method)


class _Rig(SimpleNamespace):
    channel: FailoverChannel
    channels: list[_Channel]
    clock: SimpleNamespace
    scheduled: list[tuple[float, Callable[[], None]]]

    def tick(self, seconds: float) -> None:
        self.clock.now += seconds

    def retirements(self) -> list[Callable[[], None]]:
        return [target for delay, target in self.scheduled if delay == RETIRE_AFTER_SECONDS]

    def checks(self) -> list[Callable[[], None]]:
        return [target for delay, target in self.scheduled if delay == CHECK_INTERVAL_SECONDS]


@pytest.fixture
def rig() -> Iterator[_Rig]:
    channels: list[_Channel] = []
    clock = SimpleNamespace(now=1000.0)
    scheduled: list[tuple[float, Callable[[], None]]] = []

    def create() -> _Channel:
        channels.append(_Channel(f"channel-{len(channels)}", lambda: clock.now))
        return channels[-1]

    channel = FailoverChannel(
        create,
        PROBE,
        clock=lambda: clock.now,
        spawn=lambda round_: round_(),
        schedule=lambda delay, target: scheduled.append((delay, target)),
    )
    yield _Rig(channel=channel, channels=channels, clock=clock, scheduled=scheduled)


@pytest.fixture(autouse=True)
def _emitted(caplog: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps each record with its thread and what it printed then.

    A thread's name and ident may be another's, and a record's arguments may
    change once it is printed. One that cannot be printed is kept too.
    """
    handler = caplog.handler
    emitted: list[tuple[threading.Thread, logging.LogRecord, str]] = []
    print_ = handler.format

    def note(record: logging.LogRecord) -> str:
        printed = "(cannot be printed)"
        try:
            printed = print_(record)
            return printed
        finally:
            emitted.append((threading.current_thread(), record, printed))

    monkeypatch.setitem(vars(handler), "format", note)
    monkeypatch.setitem(vars(handler), "emitted", emitted)


def _logged(caplog: Any, rounds: _Rounds | None = None) -> list[tuple[logging.LogRecord, str]]:
    """What this thread has logged in this phase, and the probe ``rounds`` on theirs."""
    ours = [threading.current_thread(), *(rounds.threads if rounds else ())]
    kept = {id(record) for record in caplog.records}
    return [
        (record, printed)
        for thread, record, printed in caplog.handler.emitted
        if thread in ours and id(record) in kept
    ]


def _records(caplog: Any, rounds: _Rounds | None = None) -> list[logging.LogRecord]:
    return [record for record, _ in _logged(caplog, rounds) if record.name == LOGGER]


def _messages(caplog: Any, rounds: _Rounds | None = None) -> list[str]:
    return [record.getMessage() for record in _records(caplog, rounds)]


def _text(caplog: Any) -> str:
    """All that this thread printed through any logger, an exception's text with it."""
    return "\n".join(printed for _, printed in _logged(caplog))


def _assert_nothing_private(caplog: Any) -> None:
    """Neither in what this thread printed, nor in what a thread that the code started did."""
    assert "private" not in _text(caplog)
    assert "private-token" not in caplog.text
    assert "spanner.private" not in caplog.text


def _fail(
    call: Any, times: int = 1, rig: _Rig | None = None, timeout: float = 0.5, gap: float = 0.5
) -> None:
    for _ in range(times):
        if rig is not None:
            rig.tick(gap)
        with pytest.raises(grpc.RpcError):
            call(b"request", timeout=timeout)


# A call may end a little after its deadline, as gRPC's client has it.
@pytest.mark.parametrize("timeout, took", [(0.5, 0.0), (0.2, 0.25)])
def test_fails_over_after_deadlines_in_a_row_when_only_the_standby_answers(
    rig: _Rig, caplog: Any, timeout: float, took: float
) -> None:
    active, standby = rig.channels
    # The stall is a second, from the first call's start to the third one's end.
    gap = (1.0 - 3 * took) / 2

    def silent(_method: str, _request: Any) -> _Call:
        rig.tick(took)
        return _Call(DEADLINE)

    active.reply = silent
    standby.reply = _answers_probe
    call = rig.channel.unary_unary(EXECUTE_SQL)

    def slow_probe(method: str, request: Any) -> _Call:
        rig.tick(0.2)
        return _Call(DEADLINE)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(call, 2, rig, timeout, gap)
        assert len(rig.channels) == 2
        active.reply = lambda method, request: (
            slow_probe(method, request) if method == PROBE.method else silent(method, request)
        )
        _fail(call, 1, rig, timeout, gap)

    # The multicallable made before the move now reaches the standby: GAPIC
    # keeps its stubs, so the choice is made per call.
    assert call(b"request") == EXECUTE_SQL
    assert (active.calls(), standby.calls()) == (3, 1)
    assert active.calls(PROBE.method) == standby.calls(PROBE.method) == 1
    assert _messages(caplog) == [
        "spanner channel failover client=primary reason=deadline_streak stalled_ms=1000 "
        "waiting=0 deadline_streak=3 probe_ms=200 failovers=1"
    ]
    ((record, _),) = _logged(caplog)
    assert record.levelno == logging.WARNING
    # A new standby is built, and the old channel is closed after the grace period.
    assert len(rig.channels) == 3
    (retire,) = rig.retirements()
    # Past the 20 second budget and BatchCreateSessions' 60 second default.
    assert RETIRE_AFTER_SECONDS > 60.0
    assert not active.closed
    retire()
    assert active.closed


def test_fails_over_when_a_call_has_waited_with_no_answer(rig: _Rig, caplog: Any) -> None:
    active, standby = rig.channels
    pending = _Call(code=None)
    active.reply = lambda method, request: pending if method == STREAMING_SQL else _Call(DEADLINE)
    standby.reply = _answers_probe
    stream = rig.channel.unary_stream(STREAMING_SQL)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert stream(b"request") is pending
        rig.tick(STALL_SECONDS - 0.1)
        assert stream(b"request") is pending  # still inside the window
        assert len(rig.channels) == 2
        rig.tick(0.1)
        # The call that notices still goes out on the old channel.
        assert stream(b"request") is pending

    assert _messages(caplog) == [
        "spanner channel failover client=primary reason=waiting stalled_ms=3000 "
        "waiting=3 deadline_streak=0 probe_ms=0 failovers=1"
    ]
    assert stream(b"request") is not pending
    # The stuck calls end when their deadline comes, without touching the new channel.
    pending.finish(DEADLINE)
    assert rig.channel._active.channel is standby


def test_spanner_wide_silence_never_moves_traffic(rig: _Rig, caplog: Any) -> None:
    active, standby = rig.channels
    active.reply = _silent
    standby.reply = _silent
    call = rig.channel.unary_unary(EXECUTE_SQL)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(call, 3, rig)
        _fail(call, 3, rig)  # inside the probe interval: no second round

    assert rig.channel._active.channel is active
    assert len(rig.channels) == 2 and not rig.retirements()
    assert active.calls(PROBE.method) == standby.calls(PROBE.method) == 1
    assert _messages(caplog) == [
        "spanner channel probe kept client=primary reason=deadline_streak standby=silent "
        "active=silent stalled_ms=1000 probe_ms=0"
    ]
    assert _logged(caplog)[0][0].levelno == logging.INFO


def test_a_connection_that_answers_the_probe_keeps_its_traffic(rig: _Rig, caplog: Any) -> None:
    """Slow statements on a live connection: the cheap call still gets through."""
    active, standby = rig.channels
    standby.reply = _answers_probe
    pending = _Call(code=None)

    def active_reply(method: str, request: Any) -> _Call:
        if method == PROBE.method:
            rig.tick(0.1)
            return _Call(NOT_FOUND)
        return pending

    active.reply = active_reply
    call = rig.channel.unary_unary(EXECUTE_SQL)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        call.future(b"request")
        rig.tick(STALL_SECONDS)
        call.future(b"request")

    assert rig.channel._active.channel is active
    assert _messages(caplog) == [
        "spanner channel probe kept client=primary reason=waiting standby=answered "
        "active=answered stalled_ms=3000 probe_ms=100"
    ]
    # The probe's answer counts: the waiting calls are older than it now.
    rig.tick(PROBE_INTERVAL_SECONDS)
    call.future(b"request")
    assert len(_messages(caplog)) == 1


def test_a_real_answer_during_the_probe_keeps_the_traffic(rig: _Rig, caplog: Any) -> None:
    active, standby = rig.channels
    active.reply = _silent
    call = rig.channel.unary_unary(EXECUTE_SQL)

    def standby_reply(method: str, request: Any) -> _Call:
        if method == PROBE.method:
            # Meanwhile, a statement on the active channel comes back.
            rig.tick(0.1)
            active.reply = lambda m, r: _Call(DEADLINE) if m == PROBE.method else _Call(OK, m)
            assert call(b"request") == EXECUTE_SQL
            return _Call(NOT_FOUND)
        return _Call(OK, method)

    standby.reply = standby_reply
    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(call, 3, rig)

    assert rig.channel._active.channel is active
    assert _messages(caplog) == [
        "spanner channel probe kept client=primary reason=deadline_streak standby=answered "
        "active=silent stalled_ms=1000 probe_ms=100"
    ]


def test_a_stream_that_ends_ok_is_an_answer_and_leaves_nothing_in_flight(rig: _Rig) -> None:
    """Most reads are ExecuteStreamingSql: a stream counts when it ends."""
    active = rig.channels[0]
    pending = _Call(code=None)
    active.reply = lambda method, request: pending if method == STREAMING_SQL else _Call(DEADLINE)
    lane = rig.channel._active
    _fail(rig.channel.unary_unary(EXECUTE_SQL), 2, rig)
    assert lane.deadline_streak == 2

    rig.tick(0.5)
    assert rig.channel.unary_stream(STREAMING_SQL)(b"request") is pending
    assert len(lane.inflight) == 1
    rig.tick(0.25)
    pending.finish(OK)

    assert lane.inflight == {}
    assert lane.last_answer == rig.clock.now
    assert lane.deadline_streak == 0


def test_a_future_that_ends_ok_is_an_answer_and_leaves_nothing_in_flight(rig: _Rig) -> None:
    active = rig.channels[0]
    pending = _Call(code=None)
    lane = rig.channel._active
    call = rig.channel.unary_unary(EXECUTE_SQL)
    active.reply = _silent
    _fail(call, 2, rig)

    active.reply = lambda method, request: pending
    rig.tick(0.5)
    assert call.future(b"request") is pending
    assert len(lane.inflight) == 1
    rig.tick(0.25)
    pending.finish(OK)

    assert lane.inflight == {}
    assert lane.last_answer == rig.clock.now
    assert lane.deadline_streak == 0


@pytest.mark.parametrize("seconds", [7.25, 0.5, 0.2, 0.0, None])
def test_every_kind_of_call_keeps_the_callers_deadline_and_metadata(rig: _Rig, seconds: Any) -> None:
    """gRPC ends a call at the deadline it is given, and never without one."""
    rig.channel.unary_unary(EXECUTE_SQL)(b"a", timeout=seconds, metadata=(("k", "1"),))
    rig.channel.unary_unary(EXECUTE_SQL).with_call(b"b", timeout=seconds, metadata=(("k", "2"),))
    rig.channel.unary_unary(EXECUTE_SQL).future(b"c", timeout=seconds, metadata=(("k", "3"),))
    rig.channel.unary_stream(STREAMING_SQL)(b"d", timeout=seconds, metadata=(("k", "4"),))
    # Each argument goes through on its own, too.
    rig.channel.unary_unary(EXECUTE_SQL)(b"e", timeout=seconds)
    rig.channel.unary_unary(EXECUTE_SQL).with_call(b"f", timeout=seconds)
    rig.channel.unary_unary(EXECUTE_SQL).future(b"g", timeout=seconds)
    rig.channel.unary_stream(STREAMING_SQL)(b"h", timeout=seconds)
    assert rig.channels[0].sent == [
        (EXECUTE_SQL, b"a", seconds),
        (EXECUTE_SQL, b"b", seconds),
        (EXECUTE_SQL, b"c", seconds),
        (STREAMING_SQL, b"d", seconds),
        (EXECUTE_SQL, b"e", seconds),
        (EXECUTE_SQL, b"f", seconds),
        (EXECUTE_SQL, b"g", seconds),
        (STREAMING_SQL, b"h", seconds),
    ]
    assert rig.channels[0].metadata == [(("k", number),) for number in "1234"] + [None] * 4


@pytest.mark.parametrize("standby_answers", [True, False])
@pytest.mark.parametrize("seconds", [PROBE_TIMEOUT_SECONDS, 0.5, 30.25])
def test_a_probe_is_waited_for_a_second_past_its_deadline(
    rig: _Rig, caplog: Any, seconds: float, standby_answers: bool
) -> None:
    """The deadline ends a probe that nothing answers. A shorter wait would take
    an answer in its last second for silence, and the standby's silence for a
    fault of the probe."""
    waits: list[tuple[str, Any]] = []

    class Probe(_Call):
        def __init__(self, name: str) -> None:
            super().__init__(None)
            self.name = name
            # Its own deadline ends it, a little late, as gRPC's client does.
            self.ends = rig.clock.now + seconds + 0.25

        def result(self, timeout: Any = None) -> Any:
            waits.append((self.name, timeout))
            if self.name == "standby" and standby_answers:
                self.finish(OK)
            else:
                rig.tick(max(0.0, self.ends - rig.clock.now))
                self.finish(DEADLINE)
            return super().result(timeout)

        def details(self) -> str:
            return "Deadline Exceeded"

    rig.channel._probe = dataclasses.replace(PROBE, timeout=seconds)
    active, standby = rig.channels
    active.reply = lambda method, _request: (
        Probe("active") if method == PROBE.method else _Call(DEADLINE)
    )
    standby.reply = lambda _method, _request: Probe("standby")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(rig.channel.unary_unary(EXECUTE_SQL), 3, rig)

    (message,) = _messages(caplog)
    # The two run at once, so two silent ones take no longer than one.
    took = f" probe_ms={round((seconds + 0.25) * 1000)}"
    if standby_answers:
        assert rig.channel._active.channel is standby
        assert took + " " in message
    else:
        assert rig.channel._active.channel is active
        assert message == (
            "spanner channel probe kept client=primary reason=deadline_streak "
            f"standby=silent active=silent stalled_ms=1000{took}"
        )
    assert active.sent[-1] == standby.sent[0] == (PROBE.method, PROBE.request, seconds)
    assert waits == [("standby", seconds + 1.0), ("active", seconds + 1.0)]


# Its end may be told a little after its deadline.
@pytest.mark.parametrize("seconds, took", [(None, 0.0), (0.5, 0.75)])
def test_a_stream_that_reaches_its_deadline_extends_the_streak(
    rig: _Rig, seconds: float | None, took: float
) -> None:
    active, standby = rig.channels
    standby.reply = _answers_probe
    pending = _Call(code=None)
    active.reply = lambda method, request: pending if method == STREAMING_SQL else _Call(DEADLINE)
    _fail(rig.channel.unary_unary(EXECUTE_SQL), 2, rig)
    rig.channel.unary_stream(STREAMING_SQL)(b"request", timeout=seconds)

    first = rig.channel._active
    assert len(first.inflight) == 1

    rig.tick(took)
    pending.finish(DEADLINE)

    assert pending.time_remaining() == (None if seconds is None else 0.0)
    assert first.inflight == {}
    assert first.channel is active
    assert rig.channel._active.channel is standby


def test_the_stall_check_runs_while_calls_wait_and_never_when_idle(rig: _Rig, caplog: Any) -> None:
    """A stuck connection may see no call start or end: a timer looks instead."""
    active, standby = rig.channels
    standby.reply = _answers_probe
    pending = _Call(code=None)
    active.reply = lambda method, request: pending if method == STREAMING_SQL else _Call(DEADLINE)
    stream = rig.channel.unary_stream(STREAMING_SQL)
    assert rig.checks() == []

    with caplog.at_level(logging.INFO, logger=LOGGER):
        stream(b"request")
        stream(b"request")  # one timer, however many calls
        (check,) = rig.checks()
        rig.scheduled.clear()
        rig.tick(CHECK_INTERVAL_SECONDS)
        check()
        (check,) = rig.checks()  # still waiting: armed again
        rig.scheduled.clear()
        rig.tick(STALL_SECONDS - CHECK_INTERVAL_SECONDS)
        check()

    assert _messages(caplog) == [
        "spanner channel failover client=primary reason=waiting stalled_ms=3000 "
        "waiting=2 deadline_streak=0 probe_ms=0 failovers=1"
    ]
    # The timer already armed finds nothing in flight on the new channel and
    # stops; none runs again until a call starts.
    (check,) = rig.checks()
    rig.scheduled.clear()
    check()
    assert rig.checks() == []
    rig.channel.unary_unary(EXECUTE_SQL)(b"request")
    (check,) = rig.checks()
    rig.scheduled.clear()
    check()
    assert rig.checks() == []


def test_stalled_time_starts_with_the_first_call_that_got_no_answer(rig: _Rig, caplog: Any) -> None:
    """Not with the last answer: an idle connection has not been stalled all along."""
    rig.channels[0].reply = _silent
    rig.channels[1].reply = _answers_probe
    rig.tick(600.0)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(rig.channel.unary_unary(EXECUTE_SQL), 3, rig)

    assert _messages(caplog)[0].startswith(
        "spanner channel failover client=primary reason=deadline_streak stalled_ms=1000 "
    )


def test_an_answer_resets_the_deadline_streak(rig: _Rig) -> None:
    active, standby = rig.channels
    standby.reply = _answers_probe
    outcomes = iter([DEADLINE, DEADLINE, NOT_FOUND, DEADLINE, DEADLINE])
    active.reply = lambda method, request: _Call(next(outcomes))
    call = rig.channel.unary_unary(EXECUTE_SQL)

    _fail(call, 5, rig)

    assert active.calls(PROBE.method) == standby.calls(PROBE.method) == 0
    assert rig.channel._active.channel is active


def test_failovers_are_at_most_one_a_minute(rig: _Rig, caplog: Any) -> None:
    rig.channels[0].reply = _silent
    rig.channels[1].reply = _silent
    call = rig.channel.unary_unary(EXECUTE_SQL)

    def answer_then_go_silent(channel: _Channel) -> None:
        channel.reply = lambda method, request: (
            _Call(NOT_FOUND) if method == PROBE.method else _Call(DEADLINE)
        )

    answer_then_go_silent(rig.channels[1])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _fail(call, 3, rig)
        assert rig.channel._active.channel is rig.channels[1]
        # The new connection stalls too, and a fresh standby would answer.
        answer_then_go_silent(rig.channels[2])
        rig.channels[1].reply = _silent
        _fail(call, 10, rig)
        assert rig.channel._active.channel is rig.channels[1]
        assert rig.channels[2].calls(PROBE.method) == 0
        rig.tick(FAILOVER_INTERVAL_SECONDS - 10 * 0.5 - 0.5)
        _fail(call, 1, rig)

    assert rig.channel._active.channel is rig.channels[2]
    assert [m.split(" stalled_ms=")[0] for m in _messages(caplog)] == [
        "spanner channel failover client=primary reason=deadline_streak",
        "spanner channel failover client=primary reason=deadline_streak",
    ]
    assert _messages(caplog)[1].endswith(" failovers=2")


def test_probe_rounds_are_spaced_out(rig: _Rig, caplog: Any) -> None:
    rig.channels[0].reply = _silent
    rig.channels[1].reply = _silent
    call = rig.channel.unary_unary(EXECUTE_SQL)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(call, 3, rig)
        rig.tick(PROBE_INTERVAL_SECONDS - 0.25)
        _fail(call, 1)
        assert len(_messages(caplog)) == 1
        rig.tick(0.25)
        _fail(call, 1)

    assert len(_messages(caplog)) == 2
    assert rig.channels[1].calls(PROBE.method) == 2


def test_watchers_follow_the_active_channel(rig: _Rig) -> None:
    active, standby = rig.channels
    active.reply = _silent
    standby.reply = _answers_probe

    def watcher(_state: Any) -> None:
        return None

    rig.channel.subscribe(watcher, try_to_connect=False)
    assert active.subscribed == [(watcher, False)]
    _fail(rig.channel.unary_unary(EXECUTE_SQL), 3, rig)

    assert active.subscribed == []
    assert standby.subscribed == [(watcher, False)]
    rig.channel.unsubscribe(watcher)
    assert standby.subscribed == []
    assert rig.channel._subscriptions == []


def test_a_broken_probe_never_moves_traffic(rig: _Rig, caplog: Any) -> None:
    def broken(_method: str, _request: Any) -> _Call:
        raise RuntimeError(PRIVATE_TEXT)

    rig.channels[0].reply = _silent
    rig.channels[1].reply = broken
    call = rig.channel.unary_unary(EXECUTE_SQL)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        _fail(call, 3, rig)
        rig.tick(PROBE_INTERVAL_SECONDS)
        _fail(call, 1)

    assert rig.channel._active.channel is rig.channels[0]
    assert (
        _messages(caplog)
        == ["spanner channel probe unavailable client=primary error_class=RuntimeError"] * 2
    )


def test_lines_carry_fixed_words_and_numbers_only(rig: _Rig, caplog: Any) -> None:
    rig.channels[0].reply = _silent
    rig.channels[1].reply = _answers_probe
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _fail(rig.channel.unary_unary(EXECUTE_SQL), 3, rig)

    ours = _records(caplog)
    assert len(ours) == 1
    assert all(record.exc_info is None and record.stack_info is None for record in ours)
    _assert_nothing_private(caplog)
    assert all(isinstance(arg, str | int) for record in ours for arg in record.args or ())


@pytest.mark.parametrize(
    ("standby_reply", "expected"),
    [
        (
            _answers_probe,
            "spanner channel failover client=primary reason=deadline_streak stalled_ms=1000 "
            "waiting=0 deadline_streak=3 probe_ms=0 failovers=1",
        ),
        (
            _silent,
            "spanner channel probe kept client=primary reason=deadline_streak standby=silent "
            "active=silent stalled_ms=1000 probe_ms=0",
        ),
    ],
    ids=["failover", "probe-kept"],
)
def test_lines_stay_readable_on_the_settle_drain_worker(
    rig: _Rig, caplog: Any, standby_reply: Callable[[str, Any], _Call], expected: str
) -> None:
    # The worker scrubs every other module's record down to its logger and
    # level (2026-11-13: seven drain lines read "level=INFO exception_class=none").
    from trusted_router.services.settle_drain_observability import install_logging

    rig.channels[0].reply = _silent
    rig.channels[1].reply = standby_reply
    cleanup = install_logging()
    try:
        with caplog.at_level(logging.INFO, logger=LOGGER):
            _fail(rig.channel.unary_unary(EXECUTE_SQL), 3, rig)
    finally:
        cleanup()
    assert _messages(caplog) == [expected]


def test_what_is_scheduled_runs_on_a_daemon_timer_of_its_delay() -> None:
    """A timer that is no daemon would hold up the exit of the process."""
    started: list[tuple[float, Any, bool]] = []

    class Timer(threading.Timer):
        def start(self) -> None:
            started.append((self.interval, self.function, self.daemon))

    # The function on its own names: the module's channels keep their timers.
    schedule = FunctionType(
        failover._schedule.__code__,
        {**vars(failover), "threading": SimpleNamespace(Timer=Timer)},
    )

    def target() -> None:
        raise AssertionError("ran before its delay")

    schedule(65.0, target)

    assert started == [(65.0, target, True)]


def test_close_closes_every_channel(rig: _Rig) -> None:
    rig.channels[0].reply = _silent
    rig.channels[1].reply = _answers_probe
    _fail(rig.channel.unary_unary(EXECUTE_SQL), 3, rig)

    rig.channel.close()

    assert [channel.closed for channel in rig.channels] == [True, True, True]


def test_a_failed_replacement_is_built_by_the_next_round(caplog: Any) -> None:
    channels: list[_Channel] = []
    clock = SimpleNamespace(now=1000.0)
    broken = {"next": False}

    def create() -> _Channel:
        if broken["next"]:
            broken["next"] = False
            raise RuntimeError(PRIVATE_TEXT)
        channels.append(_Channel(f"channel-{len(channels)}"))
        channels[-1].reply = _answers_probe
        return channels[-1]

    channel = FailoverChannel(
        create,
        PROBE,
        clock=lambda: clock.now,
        spawn=lambda round_: round_(),
        schedule=lambda delay, target: None,
    )
    channels[0].reply = _silent
    call = channel.unary_unary(EXECUTE_SQL)
    broken["next"] = True
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(3):
            with pytest.raises(grpc.RpcError):
                call(b"request")
        assert channel._standby is None
        channels[1].reply = _silent
        clock.now += FAILOVER_INTERVAL_SECONDS
        for _ in range(3):
            with pytest.raises(grpc.RpcError):
                call(b"request")

    assert channel._active.channel is channels[2]
    assert _messages(caplog)[1] == (
        "spanner channel standby unavailable client=primary error_class=RuntimeError"
    )
    _assert_nothing_private(caplog)


@pytest.mark.parametrize(
    ("value", "enabled"),
    [(None, True), ("1", True), ("true", True), ("0", False), ("false", False), (" OFF ", False)],
)
def test_kill_switch(monkeypatch: Any, value: str | None, enabled: bool) -> None:
    if value is None:
        monkeypatch.delenv(failover.ENABLED_ENV, raising=False)
    else:
        monkeypatch.setenv(failover.ENABLED_ENV, value)

    assert failover.channel_failover_enabled() is enabled


def test_switched_off_leaves_the_sdk_to_build_its_own_client(caplog: Any) -> None:
    database = SimpleNamespace(_spanner_api=None)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        failover.install_spanner_channel_failover(database, enabled=False)

    assert database._spanner_api is None
    assert _messages(caplog) == ["spanner channel failover off client=primary"]


class _Pool:
    def __init__(self, *failures: Exception) -> None:
        self.failures = list(failures)
        self.binds = 0

    def bind(self, database: Any) -> None:
        self.binds += 1
        if self.failures:
            raise self.failures.pop(0)


def test_a_failed_bind_on_the_failover_client_is_retried_on_the_sdks(caplog: Any) -> None:
    closed: list[bool] = []
    transport = SimpleNamespace(close=lambda: closed.append(True))
    database = SimpleNamespace(
        _spanner_api=SimpleNamespace(transport=transport),
        _trusted_router_channel_failover=True,
    )
    pool = _Pool(RuntimeError(PRIVATE_TEXT))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        failover.bind_session_pool(database, pool)

    assert pool.binds == 2
    assert closed == [True]
    assert database._spanner_api is None
    assert _messages(caplog) == [
        "spanner channel failover dropped client=primary error_class=RuntimeError"
    ]
    _assert_nothing_private(caplog)


def test_a_failed_bind_without_failover_is_the_callers() -> None:
    database = SimpleNamespace(_spanner_api=object())
    pool = _Pool(RuntimeError("no sessions"))
    with pytest.raises(RuntimeError, match="no sessions"):
        failover.bind_session_pool(database, pool)
    assert pool.binds == 1

    retried = SimpleNamespace(
        _spanner_api=SimpleNamespace(transport=SimpleNamespace(close=lambda: None)),
        _trusted_router_channel_failover=True,
    )
    pool = _Pool(RuntimeError("first"), RuntimeError("second"))
    with pytest.raises(RuntimeError, match="second"):
        failover.bind_session_pool(retried, pool)
    assert pool.binds == 2


def test_install_never_raises(caplog: Any) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        failover.install_spanner_channel_failover(object())

    assert _messages(caplog) == [
        "spanner channel failover unavailable client=primary error_class=AttributeError"
    ]


# Real gRPC, one machine.


class _Server(grpc.GenericRpcHandler):
    """Answers until told to answer no call on some connections, which stay open."""

    def __init__(self) -> None:
        self.peers: list[str] = []
        self.stuck: set[str] = set()
        self.stuck_everywhere = False
        self.release = threading.Event()
        self._workers = futures.ThreadPoolExecutor(max_workers=32)
        self._server = grpc.server(self._workers)
        self._server.add_generic_rpc_handlers((self,))
        self.target = f"127.0.0.1:{self._server.add_insecure_port('127.0.0.1:0')}"
        self._server.start()

    def service(self, details: Any) -> Any:
        if details.method == "/test/Stream":
            return grpc.unary_stream_rpc_method_handler(self._stream)
        if details.method == "/test/HalfStream":
            return grpc.unary_stream_rpc_method_handler(self._half_stream)
        if details.method == "/test/Probe":
            return grpc.unary_unary_rpc_method_handler(self._probe)
        return grpc.unary_unary_rpc_method_handler(self._call)

    def _arrive(self, context: Any) -> None:
        peer = context.peer()
        if peer:
            self.peers.append(peer)
        # A call that its own deadline ended on the way here has no peer.
        if not peer or self.stuck_everywhere or peer in self.stuck:
            # What the caller sees once its deadline has passed.
            context.abort(DEADLINE, "held past the deadline")

    def _call(self, request: bytes, context: Any) -> bytes:
        if request == NO_TIME:
            # Only the caller's own deadline may end it.
            assert self.release.wait(GUARD)
        self._arrive(context)
        return request

    def _stream(self, request: bytes, context: Any) -> Iterator[bytes]:
        self._arrive(context)
        yield request
        yield context.peer().encode()

    def _half_stream(self, request: bytes, context: Any) -> Iterator[bytes]:
        """One message, then nothing until the test lets the deadline come."""
        self._arrive(context)
        yield request
        assert self.release.wait(GUARD)
        context.abort(DEADLINE, "held past the deadline")

    def _probe(self, request: bytes, context: Any) -> bytes:
        self._arrive(context)
        context.abort(grpc.StatusCode.NOT_FOUND, "no such session")
        return b""

    def stop(self) -> None:
        self.release.set()
        assert self._server.stop(0).wait(GUARD)
        self._workers.shutdown()


@pytest.fixture
def server() -> Iterator[_Server]:
    running = _Server()
    yield running
    running.stop()


class _Local(FailoverChannel):
    """Over real channels, on a clock that stands still, so that a slow machine
    never looks like a stall. Keeps the status of every call that has ended."""

    def __init__(self, server: _Server, rounds: _Rounds, options: list[Any]) -> None:
        self.ended: queue.Queue[Any] = queue.Queue()
        super().__init__(
            functools.partial(grpc.insecure_channel, server.target, options=options),
            ChannelProbe(method="/test/Probe", request=b"", timeout=GUARD),
            clock=lambda: 1000.53125,
            spawn=rounds.spawn,
            schedule=lambda _delay, _target: None,
        )

    def _end(self, lane: Any, token: int, status: Any) -> None:
        super()._end(lane, token, status)
        self.ended.put(status)


class _Rounds:
    """The probe rounds of the channels given its ``spawn``, each on the thread
    that the channel's own default would have given it."""

    def __init__(self, spawn: Callable[[Callable[[], None]], None]) -> None:
        self._spawn = spawn
        self._started = 0
        self._workers: queue.Queue[threading.Thread] = queue.Queue()
        self.threads: list[threading.Thread] = []

    def spawn(self, target: Callable[[], None]) -> None:
        def round_() -> None:
            worker = threading.current_thread()
            self.threads.append(worker)
            self._workers.put(worker)
            target()

        self._started += 1
        try:
            self._spawn(round_)
        except BaseException:
            self._started -= 1  # no thread to wait for
            raise

    def end(self) -> None:
        """Wait for each round. The call that made it due has started it."""
        while self._started:
            worker = self._workers.get(timeout=GUARD)
            self._started -= 1
            worker.join(GUARD)
            assert not worker.is_alive()


@pytest.fixture
def rounds() -> Iterator[_Rounds]:
    started = _Rounds(FailoverChannel.__init__.__kwdefaults__["spawn"])
    yield started
    started.end()


def _fail_three_calls(call: Callable[..., Any]) -> None:
    # One of them has no time at all, and its own deadline ends it.
    for request, timeout in ((b"during", GUARD), (NO_TIME, 0.0), (b"during", GUARD)):
        with pytest.raises(grpc.RpcError) as raised:
            call(request, timeout=timeout)
        assert raised.value.code() == DEADLINE


def _stall_first_connection(server: _Server, channel: FailoverChannel) -> str:
    call = channel.unary_unary("/test/Call")
    assert call(b"before", timeout=GUARD) == b"before"
    stuck = server.peers[-1]
    server.stuck.add(stuck)
    _fail_three_calls(call)
    return stuck


def test_real_grpc_moves_off_a_connection_that_stopped_answering(
    server: _Server, rounds: _Rounds, caplog: Any
) -> None:
    channel = _Local(server, rounds, [OWN_CONNECTION])
    try:
        with caplog.at_level(logging.INFO, logger=LOGGER):
            stuck = _stall_first_connection(server, channel)
            rounds.end()

        (message,) = _messages(caplog, rounds)
        assert message.startswith("spanner channel failover client=primary reason=deadline_streak ")
        assert [channel.ended.get(timeout=GUARD) for _ in range(4)] == [OK, DEADLINE, DEADLINE, DEADLINE]
        assert channel.unary_unary("/test/Call")(b"after", timeout=GUARD) == b"after"
        assert channel.ended.get(timeout=GUARD) == OK
        answer, peer = channel.unary_stream("/test/Stream")(b"s", timeout=GUARD)
        assert channel.ended.get(timeout=GUARD) == OK
        assert answer == b"s"
        assert peer.decode() != stuck
        active = channel._active
        assert active.inflight == {}
        # A stream given up before its end leaves when it is cancelled...
        abandoned = channel.unary_stream("/test/Stream")(b"s", timeout=GUARD)
        assert next(abandoned) == b"s"
        assert len(active.inflight) == 1
        abandoned.cancel()
        assert channel.ended.get(timeout=GUARD) == grpc.StatusCode.CANCELLED
        assert active.inflight == {}
        assert active.deadline_streak == 0
        # ...or when its own deadline has passed: the server would hold it...
        expired = channel.unary_stream("/test/HalfStream")(b"s", timeout=0.0)
        assert channel.ended.get(timeout=GUARD) == DEADLINE
        assert expired.time_remaining() == 0.0
        assert active.inflight == {}
        # ...or, dropped without a cancel, when its deadline comes.
        dropped = channel.unary_stream("/test/HalfStream")(b"s", timeout=GUARD)
        assert next(dropped) == b"s"
        assert len(active.inflight) == 1
        del dropped
        gc.collect()
        server.release.set()
        assert channel.ended.get(timeout=GUARD) == DEADLINE
        assert active.inflight == {}
        assert channel.ended.empty()
    finally:
        channel.close()


def test_real_grpc_without_own_connections_the_standby_shares_the_stuck_one(
    server: _Server, rounds: _Rounds, caplog: Any
) -> None:
    """Positive control: gRPC's shared connection pool defeats a plain second channel."""
    channel = _Local(server, rounds, [])
    try:
        with caplog.at_level(logging.INFO, logger=LOGGER):
            _stall_first_connection(server, channel)
            rounds.end()

        (message,) = _messages(caplog, rounds)
        assert message.startswith(
            "spanner channel probe kept client=primary reason=deadline_streak "
            "standby=silent active=silent "
        )
        assert len(set(server.peers)) == 1
    finally:
        channel.close()


def test_real_grpc_server_wide_silence_keeps_the_connection(
    server: _Server, rounds: _Rounds, caplog: Any
) -> None:
    channel = _Local(server, rounds, [OWN_CONNECTION])
    try:
        call = channel.unary_unary("/test/Call")
        assert call(b"before", timeout=GUARD) == b"before"
        server.stuck_everywhere = True
        with caplog.at_level(logging.INFO, logger=LOGGER):
            _fail_three_calls(call)
            rounds.end()

        (message,) = _messages(caplog, rounds)
        assert message.startswith(
            "spanner channel probe kept client=primary reason=deadline_streak "
            "standby=silent active=silent "
        )
        server.stuck_everywhere = False
        assert call(b"after", timeout=GUARD) == b"after"
        assert len(set(server.peers)) == 2  # the standby dialed, and carried nothing else
    finally:
        channel.close()


# The real SDK, offline.


class _SpannerLane(_Channel):
    """Stands in for one real channel under the SDK and answers like Spanner."""

    def __init__(self, tag: str, kwargs: dict[str, Any]) -> None:
        super().__init__(tag)
        self.kwargs = kwargs
        self.silent = False
        self.refuse_sessions = False
        self.unavailable_once: set[str] = set()
        self.reply = self._spanner

    def _spanner(self, method: str, request: Any) -> _Call:
        from google.cloud import spanner_v1

        name = method.rsplit("/", 1)[-1]
        if name == "GetSession" and request.name.endswith(failover.PROBE_SESSION_ID):
            return _Call(DEADLINE if self.silent else NOT_FOUND)
        if self.silent:
            return _Call(DEADLINE)
        if name in self.unavailable_once:
            self.unavailable_once.discard(name)
            return _Call(grpc.StatusCode.UNAVAILABLE)
        if name == "BatchCreateSessions" and self.refuse_sessions:
            return _Call(grpc.StatusCode.PERMISSION_DENIED)
        if name == "BatchCreateSessions":
            sessions = [
                spanner_v1.Session(name=f"{request.database}/sessions/{self.name}-{index}")
                for index in range(request.session_count)
            ]
            return _Call(OK, spanner_v1.BatchCreateSessionsResponse(session=sessions))
        if name == "GetSession":
            return _Call(OK, spanner_v1.Session(name=request.name))
        if name == "ExecuteSql":
            return _Call(OK, spanner_v1.ResultSet())
        return _Call(grpc.StatusCode.UNIMPLEMENTED)

    def requests(self, rpc: str) -> list[tuple[Any, Any]]:
        return [
            (request, timeout)
            for method, request, timeout in self.sent
            if method.rsplit("/", 1)[-1] == rpc
        ]


@pytest.fixture
def sdk_lanes(monkeypatch: Any) -> list[_SpannerLane]:
    """Each real channel the SDK would create becomes a fake lane, with its arguments."""
    from google.cloud.spanner_v1.services.spanner.transports.grpc import SpannerGrpcTransport

    monkeypatch.delenv("SPANNER_EMULATOR_HOST", raising=False)
    lanes: list[_SpannerLane] = []

    def create_channel(cls: Any, host: str, **kwargs: Any) -> _SpannerLane:
        lanes.append(_SpannerLane(f"lane{len(lanes)}", {"host": host, **kwargs}))
        return lanes[-1]

    monkeypatch.setattr(SpannerGrpcTransport, "create_channel", classmethod(create_channel))
    return lanes


def _sdk_database(credentials: Any, pool: Any = None) -> Any:
    from google.cloud import spanner
    from google.cloud.spanner_v1.database import Database

    client = spanner.Client(
        project="project", credentials=credentials, disable_builtin_metrics=True
    )
    return Database("database", client.instance("instance"), pool=pool)


def _channel_of(database: Any) -> FailoverChannel:
    """The one installed under the SDK's own interceptors."""
    channel = database.spanner_api.transport.grpc_channel
    while not isinstance(channel, FailoverChannel):
        channel = channel._channel
    return channel


def _metadata_server_credentials() -> Any:
    """Production's credential class. Nothing here ever refreshes it."""
    from google.auth import compute_engine

    return compute_engine.Credentials(universe_domain="googleapis.com")


class _ForThisThread:
    """``module`` with some names replaced, for the thread that asks for it.
    Every other thread gets the module's own."""

    def __init__(self, module: ModuleType, **replaced: Any) -> None:
        self._module = module
        self._replaced = replaced
        self._thread = threading.get_ident()

    def __getattr__(self, name: str) -> Any:
        if threading.get_ident() == self._thread and name in self._replaced:
            return self._replaced[name]
        return getattr(self._module, name)


@pytest.fixture
def sdk_clock(monkeypatch: Any) -> SimpleNamespace:
    """The clock of the store's RPC deadlines and of the SDK's own timeouts and
    retries, on the test's thread: only a retry's pause moves it, which here is
    always the middle of the range the SDK draws it from."""
    import datetime as dt
    import random
    import time

    from google.api_core import datetime_helpers
    from google.api_core.retry import retry_base, retry_unary

    from trusted_router import storage_gcp_io

    clock = SimpleNamespace(now=1000.53125, pauses=[])

    def sleep(seconds: float) -> None:
        clock.pauses.append(seconds)
        clock.now += seconds

    class DateTime(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> dt.datetime:
            return dt.datetime.fromtimestamp(clock.now, tz)

    ours = _ForThisThread(time, monotonic=lambda: clock.now, sleep=sleep)
    for reader in (storage_gcp_io, retry_base, retry_unary):
        monkeypatch.setattr(reader, "time", ours)
    monkeypatch.setattr(datetime_helpers, "datetime", _ForThisThread(dt, datetime=DateTime))
    monkeypatch.setattr(
        retry_base,
        "random",
        _ForThisThread(random, uniform=lambda low, high: (low + high) / 2),
    )
    return clock


def test_real_sdk_client_runs_on_the_failover_channel(
    sdk_lanes: list[_SpannerLane],
    sdk_clock: SimpleNamespace,
    rounds: _Rounds,
    caplog: Any,
) -> None:
    """The store's construction order, on the real SDK, with fake lanes under it.

    The stubs GAPIC built at construction send on the active lane and follow
    a failover; the deadline wrapper still caps each RPC and keeps the
    generated retry; the session pool fills on one connection and its
    sessions are used on the other; the state watch moves with the traffic.
    """
    from google.api_core import exceptions
    from google.cloud.spanner_v1 import ExecuteSqlRequest, FixedSizePool

    from trusted_router.storage_gcp_io import (
        TXN_BUDGET_SECONDS,
        configure_spanner_rpc_deadlines,
        spanner_rpc_deadline,
    )
    from trusted_router.storage_gcp_transport_watch import watch_spanner_transport

    pool = FixedSizePool(size=2)
    database = _sdk_database(_metadata_server_credentials(), pool)
    scheduled: list[tuple[float, Callable[[], None]]] = []
    with caplog.at_level(logging.INFO, logger=LOGGER):
        failover.install_spanner_channel_failover(database)
        channel = _channel_of(database)
        usual = FailoverChannel.__init__.__kwdefaults__
        assert channel._clock is usual["clock"]
        assert channel._spawn is usual["spawn"]
        assert channel._schedule is usual["schedule"]
        channel._clock = lambda: sdk_clock.now
        channel._spawn = rounds.spawn
        channel._schedule = lambda delay, target: scheduled.append((delay, target))
        for lane in (channel._active, channel._standby):
            lane.last_answer = lane.streak_since = sdk_clock.now
        pool.bind(database)
        configure_spanner_rpc_deadlines(database)
        watch_spanner_transport(database)

        api = database.spanner_api
        transport = api.transport
        assert [lane.kwargs for lane in sdk_lanes] == [sdk_lanes[0].kwargs] * 2
        arguments = sdk_lanes[0].kwargs
        # What the SDK passes its own create_channel, plus a connection per lane.
        assert arguments["host"] == "spanner.googleapis.com:443"
        assert arguments["credentials"] is transport._credentials
        assert ("grpc.keepalive_time_ms", 120000) in arguments["options"]
        assert arguments["options"][-1] == OWN_CONNECTION
        ((created, _timeout),) = sdk_lanes[0].requests("BatchCreateSessions")
        assert created.session_count == 2
        assert sdk_lanes[1].sent == []
        assert len(sdk_lanes[0].subscribed) == 1

        session = pool.get()
        assert session.name.rsplit("/", 1)[-1] in {"lane0-0", "lane0-1"}
        request = ExecuteSqlRequest(session=session.name, sql="SELECT 1")
        sdk_lanes[0].silent = True
        for _ in range(3):
            with pytest.raises(exceptions.DeadlineExceeded) as raised:
                api.execute_sql(request=request)
            assert getattr(raised.value, "tr_spanner_rpc_method", None) == "execute_sql"
        rounds.end()
        assert any(
            message.startswith("spanner channel failover client=primary ")
            for message in _messages(caplog, rounds)
        )

    # The same stubs and the same pooled session, on the other connection.
    assert session.exists()
    (get_session, _timeout) = sdk_lanes[1].requests("GetSession")[-1]
    assert get_session.name == session.name
    sdk_lanes[1].unavailable_once.add("ExecuteSql")
    with spanner_rpc_deadline(sdk_clock.now + 5.0):
        api.execute_sql(request=request)
    attempts = sdk_lanes[1].requests("ExecuteSql")
    assert [sent.session for sent, _timeout in attempts] == [session.name] * 2
    (pause,) = sdk_clock.pauses
    assert pause > 0
    assert [timeout for _sent, timeout in attempts] == [5.0, pytest.approx(5.0 - pause)]
    api.execute_sql(request=request)
    assert 5.0 < sdk_lanes[1].requests("ExecuteSql")[-1][1] == TXN_BUDGET_SECONDS
    assert sdk_lanes[0].subscribed == [] and len(sdk_lanes[1].subscribed) == 1
    assert len(sdk_lanes) == 3
    # The connection given up closes once the calls it still had are over.
    (retire,) = [target for delay, target in scheduled if delay == RETIRE_AFTER_SECONDS]
    assert not sdk_lanes[0].closed
    retire()
    assert [lane.closed for lane in sdk_lanes] == [True, False, False]
    pool.put(session)
    transport.close()


def test_pool_fills_on_the_sdks_own_client_when_the_failover_client_fails(
    sdk_lanes: list[_SpannerLane], caplog: Any
) -> None:
    from google.cloud.spanner_v1 import FixedSizePool

    pool = FixedSizePool(size=2)
    database = _sdk_database(_metadata_server_credentials(), pool)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        failover.install_spanner_channel_failover(database)
        sdk_lanes[0].refuse_sessions = True
        failover.bind_session_pool(database, pool)

    assert _messages(caplog) == [
        "spanner channel failover armed client=primary",
        "spanner channel failover dropped client=primary error_class=PermissionDenied",
    ]
    assert [lane.closed for lane in sdk_lanes[:2]] == [True, True]
    (sdk_own,) = sdk_lanes[2:]
    assert OWN_CONNECTION not in sdk_own.kwargs["options"]
    ((created, _timeout),) = sdk_own.requests("BatchCreateSessions")
    assert created.session_count == 2
    assert pool.get().name.rsplit("/", 1)[-1] in {"lane2-0", "lane2-1"}
    database.spanner_api.transport.close()


def test_every_lane_signs_with_the_credentials_the_watch_prepares(monkeypatch: Any) -> None:
    """Real channels, never asked to connect.

    Each one's auth plugin holds ``transport._credentials``, the object the
    watch sets to non-blocking refresh, including a standby built later.
    """
    import google.auth.transport.grpc as auth_grpc
    from google.auth import compute_engine

    from trusted_router.storage_gcp_transport_watch import _TimedRefresh, watch_spanner_transport

    monkeypatch.delenv("SPANNER_EMULATOR_HOST", raising=False)
    signers: list[Any] = []
    options: list[Any] = []

    real_plugin_init = auth_grpc.AuthMetadataPlugin.__init__

    def plugin_init(plugin: Any, credentials: Any, *args: Any, **kwargs: Any) -> None:
        signers.append(credentials)
        real_plugin_init(plugin, credentials, *args, **kwargs)

    real_secure_channel = grpc.secure_channel

    def secure_channel(target: str, credentials: Any, **kwargs: Any) -> Any:
        options.append(kwargs.get("options"))
        return real_secure_channel(target, credentials, **kwargs)

    monkeypatch.setattr(auth_grpc.AuthMetadataPlugin, "__init__", plugin_init)
    monkeypatch.setattr(grpc, "secure_channel", secure_channel)

    database = _sdk_database(_metadata_server_credentials())
    failover.install_spanner_channel_failover(database)
    watch_spanner_transport(database)
    transport = database.spanner_api.transport
    try:
        channel = _channel_of(database)
        channel._standby = None
        channel._replace_standby()  # what a failover builds
        signing = transport._credentials
        assert isinstance(signing, compute_engine.Credentials)
        assert len(signers) == 3
        assert all(signer is signing for signer in signers)
        assert signing._use_non_blocking_refresh is True
        assert isinstance(signing.refresh, _TimedRefresh)
        assert len(options) == 3
        assert all(
            OWN_CONNECTION in sent and ("grpc.keepalive_time_ms", 120000) in sent
            for sent in options
        )
        assert len(channel._subscriptions) == 1
    finally:
        transport.close()


def test_emulator_lanes_are_insecure_and_unsigned(monkeypatch: Any, caplog: Any) -> None:
    from google.cloud import spanner
    from google.cloud.spanner_v1.database import Database

    from trusted_router.storage_gcp_io import configure_spanner_rpc_deadlines
    from trusted_router.storage_gcp_transport_watch import watch_spanner_transport

    monkeypatch.setenv("SPANNER_EMULATOR_HOST", "localhost:9010")
    targets: list[tuple[str, Any]] = []
    real_insecure_channel = grpc.insecure_channel

    def insecure_channel(target: str, **kwargs: Any) -> Any:
        targets.append((target, kwargs.get("options")))
        return real_insecure_channel(target, **kwargs)

    monkeypatch.setattr(grpc, "insecure_channel", insecure_channel)
    database = Database("database", spanner.Client(project="project").instance("instance"))
    with caplog.at_level(logging.INFO):
        failover.install_spanner_channel_failover(database)
        configure_spanner_rpc_deadlines(database)
        watch_spanner_transport(database)
    transport = database.spanner_api.transport
    try:
        assert targets == [("localhost:9010", [OWN_CONNECTION])] * 2
        assert transport._credentials is None
        assert "spanner channel failover armed client=primary" in caplog.messages
        assert "spanner credential refresh unwatched client=primary" in caplog.messages
        assert hasattr(database.spanner_api.execute_sql, "__wrapped__")
    finally:
        transport.close()


def test_a_database_whose_client_is_already_built_is_left_alone(
    sdk_lanes: list[_SpannerLane], caplog: Any
) -> None:
    database = _sdk_database(_metadata_server_credentials())
    built = database.spanner_api
    with caplog.at_level(logging.INFO, logger=LOGGER):
        failover.install_spanner_channel_failover(database)

    assert database.spanner_api is built
    assert _messages(caplog) == ["spanner channel failover skipped client=primary reason=built"]
    built.transport.close()
