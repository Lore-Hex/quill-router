"""The fast path's front door client (docs/design/fast-admission-pilot.md)."""

from __future__ import annotations

import base64
import inspect
import json
import logging
import re
import threading
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.loop_clock import HANG_GUARD_SECONDS
from trusted_router.config import Settings
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage_models import ApiKey

ROOT = Path(__file__).resolve().parents[1]


class _Door:
    """One front door's answers, by path, and the requests it saw."""

    def __init__(self, answers: dict[str, Any] | None = None, *, status_code: int = 200, raw: bytes | None = None) -> None:
        self.answers = answers or {}
        self.status_code = status_code
        self.raw = raw
        self.seen: list[tuple[str, dict[str, Any]]] = []
        self.content_types: list[tuple[str, str | None]] = []


def _transport(doors: dict[str, _Door], *, down: AbstractSet[str] = frozenset()) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        address = request.url.netloc.decode()
        if address in down:
            raise httpx.ConnectError("down", request=request)
        door = doors[address]
        door.seen.append((request.url.path, json.loads(request.content)))
        door.content_types.append((request.url.path, request.headers.get("content-type")))
        if door.raw is not None:
            return httpx.Response(door.status_code, content=door.raw)
        return httpx.Response(door.status_code, json=door.answers[request.url.path])

    return httpx.MockTransport(handle)


def _client(doors: dict[str, _Door], *, down: AbstractSet[str] = frozenset(), clock: list[float] | None = None) -> fd.FrontDoorClient:
    ticks = clock if clock is not None else [0.0]
    return fd.FrontDoorClient(
        lambda _budget: tuple(doors),
        # A worker's budget is real time, and no answer here takes any.
        timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: ticks[0],
        transport=_transport(doors, down=down),
    )


ADMIT = {"Status": "admitted", "Envelope": "sealed", "EndOfLife": "2026-10-14T05:00:00.123456789Z"}


def _gives_up_once(monkeypatch: pytest.MonkeyPatch, entered: threading.Event) -> list[float | None]:
    """Have each caller's budget end once its worker has entered, and what each
    would have waited for."""
    budgets: list[float | None] = []

    class GivesUp(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            budgets.append(timeout)
            assert entered.wait(HANG_GUARD_SECONDS)
            return False

    monkeypatch.setattr(fd, "threading", SimpleNamespace(**{**vars(threading), "Event": GivesUp}))
    return budgets


def _every_permit_comes_back(client: fd.FrontDoorClient) -> None:
    """As each worker ends."""
    for _ in range(fd.WORKERS):
        assert client._permits.acquire(timeout=HANG_GUARD_SECONDS)
    for _ in range(fd.WORKERS):
        client._permits.release()


def test_an_admitted_authorize_carries_the_envelope_and_the_end_of_life() -> None:
    door = _Door({"/v1/authorize": ADMIT})
    client = _client({"10.0.0.1:8080": door})
    got = client.authorize(workspace_id="ws", request="req-1", estimate=42, stream=False, boot=b"boot-1")
    assert got == fd.Admitted(envelope="sealed", end_of_life=datetime(2026, 10, 14, 5, 0, 0, 123456, tzinfo=UTC))
    path, body = door.seen[0]
    assert path == "/v1/authorize"
    assert body == {"Workspace": "ws", "Request": "req-1", "Estimate": 42, "Stream": False, "Boot": base64.b64encode(b"boot-1").decode()}
    assert door.content_types == [("/v1/authorize", "application/json")]


def test_a_streams_ceiling_is_sent_only_when_set() -> None:
    # docs/design/fast-admission-streams.md section 12.4, PR 4: a node
    # decodes the authorize strictly, so a body without a ceiling must be
    # the body from before the field.
    door = _Door({"/v1/authorize": ADMIT})
    client = _client({"10.0.0.1:8080": door})
    assert client.authorize(workspace_id="ws", request="r", estimate=42, stream=True, boot=b"b", ceiling=99)
    assert client.authorize(workspace_id="ws", request="r", estimate=42, stream=True, boot=b"b", ceiling=0)
    assert client.authorize(workspace_id="ws", request="r", estimate=42, stream=True, boot=b"b")
    boot = base64.b64encode(b"b").decode()
    plain = {"Workspace": "ws", "Request": "r", "Estimate": 42, "Stream": True, "Boot": boot}
    assert [body for _path, body in door.seen] == [{**plain, "Ceiling": 99}, plain, plain]


def test_a_ceiling_the_owner_would_refuse_is_not_sent() -> None:
    door = _Door({"/v1/authorize": ADMIT})
    client = _client({"10.0.0.1:8080": door})
    assert client.authorize(workspace_id="ws", request="r", estimate=42, stream=True, boot=b"b", ceiling=-1) is None
    assert client.authorize(workspace_id="ws", request="r", estimate=42, stream=True, boot=b"b", ceiling=41) is None
    assert client.authorize(workspace_id="ws", request="r", estimate=42, stream=False, boot=b"b", ceiling=99) is None
    assert door.seen == []


def test_every_authorize_member_python_sends_is_a_field_of_the_front_doors_authorize() -> None:
    # The front door decodes AuthorizeOf strictly (frontdoor/http.go): a
    # member it does not know refuses the whole authorize.
    source = (ROOT / "fastpath" / "internal" / "frontdoor" / "frontdoor.go").read_text()
    struct = re.search(r"type AuthorizeOf struct \{(.*?)\n\}", source, re.S)
    assert struct is not None
    fields = set(re.findall(r"^\t([A-Z]\w*)\s", struct.group(1), re.M))
    door = _Door({"/v1/authorize": ADMIT})
    _client({"10.0.0.1:8080": door}).authorize(
        workspace_id="ws", request="r", estimate=1, stream=True, boot=b"b", ceiling=2)
    assert set(door.seen[0][1]) <= fields and "Ceiling" in fields


@pytest.mark.parametrize("status", ["off", "busy", "invalid", "failed"])
def test_every_other_answer_is_todays_path(status: str) -> None:
    client = _client({"10.0.0.1:8080": _Door({"/v1/authorize": {"Status": status}})})
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None


def test_an_admitted_answer_without_an_envelope_is_todays_path() -> None:
    client = _client({"10.0.0.1:8080": _Door({"/v1/authorize": {"Status": "admitted", "Envelope": ""}})})
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None


def test_a_request_the_front_door_would_refuse_is_not_sent() -> None:
    door = _Door({"/v1/authorize": ADMIT})
    client = _client({"10.0.0.1:8080": door})
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"") is None
    assert client.authorize(workspace_id="", request="r", estimate=1, stream=False, boot=b"b") is None
    assert client.authorize(workspace_id="ws", request="r", estimate=-1, stream=False, boot=b"b") is None
    assert door.seen == []


def test_a_front_door_that_is_down_is_passed_over_for_the_next() -> None:
    up = _Door({"/v1/authorize": ADMIT})
    client = _client({"10.0.0.1:8080": _Door(), "10.0.0.2:8080": up}, down={"10.0.0.1:8080"})
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is not None
    assert len(up.seen) == 1


def test_no_front_door_at_all_is_todays_path() -> None:
    client = _client({})
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None


def test_calls_rotate_over_the_front_doors() -> None:
    a = _Door({"/v1/authorize": ADMIT})
    b = _Door({"/v1/authorize": ADMIT})
    client = _client({"10.0.0.1:8080": a, "10.0.0.2:8080": b})
    for _ in range(4):
        client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b")
    assert (len(a.seen), len(b.seen)) == (2, 2)


def test_the_breaker_skips_a_failing_front_door_and_tries_it_again_after_the_cooldown() -> None:
    bad = _Door(status_code=502, raw=b"owner unreachable")
    good = _Door({"/v1/authorize": ADMIT})
    clock = [0.0]
    client = _client({"10.0.0.1:8080": bad, "10.0.0.2:8080": good}, clock=clock)
    for _ in range(2 * fd.BREAKER_THRESHOLD):
        assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is not None
    # Every call reached the good door; the bad one was tried until the
    # breaker opened at the threshold, then skipped.
    assert len(bad.seen) == fd.BREAKER_THRESHOLD
    # Many more calls before the cooldown: the open breaker lets none through.
    for _ in range(4 * fd.BREAKER_THRESHOLD):
        assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is not None
    assert len(bad.seen) == fd.BREAKER_THRESHOLD
    clock[0] += fd.BREAKER_COOLDOWN_SECONDS
    # After the cooldown the door is tried again, on the calls that start
    # with it (the start rotates), and opens again at the threshold.
    for _ in range(4 * fd.BREAKER_THRESHOLD):
        assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is not None
    assert len(bad.seen) == 2 * fd.BREAKER_THRESHOLD


def test_one_call_tries_at_most_two_front_doors(monkeypatch: pytest.MonkeyPatch) -> None:
    doors = {f"10.0.0.{i}:8080": _Door() for i in range(1, 6)}
    client = _client(doors, down=set(doors))
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
    # Down doors raise before the handler records them, so count the breakers.
    assert sum(b.failures for b in client._breakers.values()) == fd.DOORS_PER_CALL


def test_one_call_stays_within_its_budget_whatever_the_doors_do() -> None:
    """Each door's request is given only what is left of the call's budget,
    and a door reached after the budget is spent is not tried at all."""
    # The worker's budget, which is real time, is a hang guard's.
    clock, budget = [0.0], HANG_GUARD_SECONDS + 30.0
    seen_timeouts: list[float] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions["timeout"]["read"])
        clock[0] += 100.0  # the door answered slowly
        raise httpx.ReadTimeout("slow", request=request)

    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080", "10.0.0.2:8080"), timeout_seconds=budget, clock=lambda: clock[0],
        transport=httpx.MockTransport(handle),
    )
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
    assert seen_timeouts == [budget, budget - 100.0]
    clock[0] = 0.0
    seen_timeouts.clear()

    def slower(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions["timeout"]["read"])
        clock[0] += 200.0
        raise httpx.ReadTimeout("slower", request=request)

    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080", "10.0.0.2:8080"), timeout_seconds=budget, clock=lambda: clock[0],
        transport=httpx.MockTransport(slower),
    )
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
    assert seen_timeouts == [budget]


def test_a_slow_membership_read_cannot_hold_the_caller_past_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller leaves while the read still runs, and what it finds is not sent to."""
    entered, gate, clock = threading.Event(), threading.Event(), [0.0]
    door = _Door({"/v1/authorize": ADMIT})

    def slow_doors(_budget: float) -> tuple[str, ...]:
        entered.set()
        assert gate.wait(HANG_GUARD_SECONDS)
        return ("10.0.0.1:8080",)

    client = fd.FrontDoorClient(
        slow_doors, timeout_seconds=0.2, clock=lambda: clock[0], transport=_transport({"10.0.0.1:8080": door}))
    budgets = _gives_up_once(monkeypatch, entered)
    try:
        assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
        assert budgets == [0.2] and not gate.is_set()
        clock[0] = 0.2
    finally:
        gate.set()
    _every_permit_comes_back(client)
    assert door.seen == []


@pytest.mark.parametrize(("took", "left"), [(0.15, 0.05), (0.2, 0.0), (9.0, 0.0)])
def test_a_worker_that_is_long_to_start_takes_of_its_callers_budget(
    monkeypatch: pytest.MonkeyPatch, took: float, left: float,
) -> None:
    clock, waits, gate = [0.0], [], threading.Event()

    class Late(threading.Thread):
        def start(self) -> None:
            super().start()
            clock[0] = took

    class Asked(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout)
            return self.is_set()

    def doors(_budget: float) -> tuple[str, ...]:
        # Its worker has not finished when its caller's wait is over.
        assert gate.wait(HANG_GUARD_SECONDS)
        return ("10.0.0.1:8080",)

    door = _Door({"/v1/authorize": ADMIT})
    client = fd.FrontDoorClient(
        doors, timeout_seconds=0.2, clock=lambda: clock[0], transport=_transport({"10.0.0.1:8080": door}))
    with monkeypatch.context() as late:
        late.setattr(fd, "threading", SimpleNamespace(**{**vars(threading), "Event": Asked, "Thread": Late}))
        try:
            assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
        finally:
            gate.set()
    assert waits == [pytest.approx(left)]
    _every_permit_comes_back(client)


def test_with_every_worker_busy_a_call_is_todays_path_at_once_and_is_never_sent_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """With every worker's permit held, a call takes none: it asks for one
    without waiting, starts no thread and sends nothing, then or later. The
    test holds the permits itself, so no schedule frees one; a race of
    holder threads against a sleep left one free on a slow runner."""
    sent: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)["Request"]))
        return httpx.Response(200, json=ADMIT)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=HANG_GUARD_SECONDS, clock=lambda: 0.0,
        transport=httpx.MockTransport(handle))
    permits = client._permits
    for _ in range(fd.WORKERS):
        assert permits.acquire(blocking=False)
    asked: list[tuple[tuple[object, ...], dict[str, object], bool]] = []

    class Spy:
        def acquire(self, *args: Any, **kwargs: Any) -> bool:
            got = permits.acquire(*args, **kwargs)
            asked.append((args, kwargs, got))
            return got

        def release(self) -> None:
            permits.release()

    # Every thread made while the refused call runs, whatever its target:
    # nothing else in this test makes one.
    started: list[object] = []
    real_thread = fd.threading.Thread

    def counted(*args: Any, **kwargs: Any) -> Any:
        started.append(kwargs.get("target"))
        return real_thread(*args, **kwargs)

    # And every sleep: the refused call falls back at once, with no backoff.
    slept: list[float] = []
    monkeypatch.setattr(client, "_permits", Spy())
    monkeypatch.setattr(fd.threading, "Thread", counted)
    monkeypatch.setattr(fd.time, "sleep", slept.append)
    assert client.authorize(workspace_id="ws", request="late", estimate=1, stream=False, boot=b"b") is None
    assert asked == [((), {"blocking": False}, False)], "asked once, without waiting, and refused"
    assert started == [] and sent == [], "nothing started, nothing sent"
    assert slept == [], "no backoff"
    monkeypatch.undo()
    # Freed, the permits leave nothing behind that sends the call later, and
    # a call now takes a worker and is sent: the refusal was the permits'.
    for _ in range(fd.WORKERS):
        permits.release()
    assert sent == []
    assert client.authorize(workspace_id="ws", request="next", estimate=1, stream=False, boot=b"b") is not None
    client.close()
    # Only the call let through was sent, as itself: the refused one never.
    assert sent == [("/v1/authorize", "next")]


def test_a_worker_keeps_its_permit_until_its_call_ends_even_after_its_caller_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker holds its permit for as long as its request runs, past its
    caller's budget: the permits bound the requests in flight, not the
    callers waiting. The door holds the request until the test lets it go."""
    gate, entered = threading.Event(), threading.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        entered.set()
        assert gate.wait(HANG_GUARD_SECONDS)
        return httpx.Response(200, json=ADMIT)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=0.05, clock=lambda: 0.0, transport=httpx.MockTransport(handle),
    )
    permits = client._permits

    def free() -> int:
        taken = 0
        while permits.acquire(blocking=False):
            taken += 1
        for _ in range(taken):
            permits.release()
        return taken

    assert free() == fd.WORKERS
    budgets = _gives_up_once(monkeypatch, entered)
    try:
        # The caller gives up at its budget; its worker is still at the door.
        assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
        assert budgets == [0.05] and entered.is_set() and not gate.is_set()
        assert free() == fd.WORKERS - 1, "the worker still holds its permit"
    finally:
        gate.set()
    _every_permit_comes_back(client)
    client.close()


def test_a_late_answer_changes_no_breaker_either_way() -> None:
    clock = [0.0]

    def answers_late(request: httpx.Request) -> httpx.Response:
        clock[0] += 1.6  # the door answers after the caller's budget
        return httpx.Response(200, json=ADMIT)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=1.5, clock=lambda: clock[0],
        transport=httpx.MockTransport(answers_late),
    )
    breaker = client._breakers.setdefault("10.0.0.1:8080", fd._Breaker())
    breaker.failures = 4
    deadline = clock[0] + 1.5
    # A good answer, late: not health (no reset) and not a failure (no open).
    assert client._call_within("/v1/authorize", {"Workspace": "ws"}, deadline) is None
    assert breaker.failures == 4

    def fails_late(request: httpx.Request) -> httpx.Response:
        clock[0] += 1.6
        raise httpx.ReadTimeout("slow", request=request)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=1.5, clock=lambda: clock[0],
        transport=httpx.MockTransport(fails_late),
    )
    breaker = client._breakers.setdefault("10.0.0.1:8080", fd._Breaker())
    breaker.failures = 4
    deadline = clock[0] + 1.5
    assert client._call_within("/v1/authorize", {"Workspace": "ws"}, deadline) is None
    assert breaker.failures == 4
    # A start past the deadline sends nothing at all.
    sent: list[str] = []

    def records(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=ADMIT)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=1.5, clock=lambda: clock[0],
        transport=httpx.MockTransport(records),
    )
    assert client._call_within("/v1/authorize", {"Workspace": "ws"}, clock[0] - 0.1) is None
    assert sent == []


def test_a_call_whose_thread_cannot_start_is_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading as real_threading

    sent: list[str] = []

    def records(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=ADMIT)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=HANG_GUARD_SECONDS, clock=lambda: 0.0,
        transport=httpx.MockTransport(records))

    def cannot_start(self: Any) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(real_threading.Thread, "start", cannot_start)
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None
    monkeypatch.undo()
    # The permit came back, and the call that could not start never runs.
    assert client.authorize(workspace_id="ws", request="r2", estimate=1, stream=False, boot=b"b") is not None
    assert sent == ["/v1/authorize"]


def test_corpus_sync_client_matches_front_door_client_for_immediate_budget_and_permit() -> None:
    import threading

    from tests.terminal_corpus.async_v1_answers import _SyncFrontDoorClient

    answers = {
        "/v1/settle": {"Status": "won", "Kind": "settle", "Charge": 75, "Outcome": "", "Cost": 0, "CostKnown": False},
        "/v1/refund": {"Status": "won", "Kind": "refund", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False},
    }

    def _build(cls: type[fd.FrontDoorClient], *, timeout: float = HANG_GUARD_SECONDS, clock_now: float = 0.0) -> tuple[fd.FrontDoorClient, _Door, list[int]]:
        door = _Door(answers)
        fd_calls = [0]

        def _doors(_budget: float) -> tuple[str, ...]:
            fd_calls[0] += 1
            return ("10.0.0.1:8080",)

        client = cls(
            _doors,
            timeout_seconds=timeout,
            clock=lambda: clock_now,
            transport=_transport({"10.0.0.1:8080": door}),
        )
        return client, door, fd_calls

    # Immediate response.
    results = []
    for cls in (fd.FrontDoorClient, _SyncFrontDoorClient):
        client, door, fd_calls = _build(cls)
        s_got = client.settle(envelope="sealed", charge=75, full=b'{"k":1}', money={"charge": 75, "estimate": 75})
        r_got = client.refund(envelope="sealed", money={"charge": 0, "estimate": 1})
        assert client._permits.acquire(blocking=False)
        client._permits.release()
        results.append((s_got, r_got, door.seen, door.content_types, fd_calls[0]))
    assert results[0] == results[1]

    # Exhausted initial budget (explicit deadline <= now, zero timeout with future deadline, and zero timeout).
    for timeout, clock_now, deadline in ((1.5, 5.0, 5.0), (1.5, 5.0, 4.0), (0.0, 0.0, 1.0), (0.0, 0.0, None)):
        budget_results = []
        for cls in (fd.FrontDoorClient, _SyncFrontDoorClient):
            client, door, fd_calls = _build(cls, timeout=timeout, clock_now=clock_now)
            pool = threading.BoundedSemaphore(1)
            raw = client._call("/v1/settle", {"Envelope": "sealed"}, permits=pool, deadline=deadline)
            assert pool.acquire(blocking=False)
            pool.release()
            raised = None
            if deadline is None:
                raised = False
                try:
                    client.settle(envelope="sealed", charge=75, full=b"{}", money={})
                except fd.FrontDoorUnavailable:
                    raised = True
            budget_results.append((raw, raised, door.seen, fd_calls[0]))
        expected_raised = True if deadline is None else None
        assert budget_results[0] == budget_results[1] == (None, expected_raised, [], 0)

    # Busy permit (custom pool and default client pool).
    permit_results = []
    for cls in (fd.FrontDoorClient, _SyncFrontDoorClient):
        client, door, fd_calls = _build(cls)
        busy_pool = threading.BoundedSemaphore(1)
        assert busy_pool.acquire(blocking=False)
        raw = client._call("/v1/settle", {"Envelope": "sealed"}, permits=busy_pool)
        still_busy = not busy_pool.acquire(blocking=False)
        busy_pool.release()
        held = 0
        while client._permits.acquire(blocking=False):
            held += 1
        raised = False
        try:
            client.settle(envelope="sealed", charge=75, full=b"{}", money={})
        except fd.FrontDoorUnavailable:
            raised = True
        for _ in range(held):
            client._permits.release()
        permit_results.append((raw, still_busy, raised, door.seen, fd_calls[0]))
    assert permit_results[0] == permit_results[1] == (None, True, True, [], 0)


class _CallersBudget:
    """Notes when it is stopped and started, and has time left as often as `left` says."""

    def __init__(self, done: list[str], left: int = 9) -> None:
        self.done, self.left = done, left

    def ask(self) -> bool:
        self.left -= 1
        if self.left >= 0:
            self.done.append("stopped")
        return self.left >= 0

    def asked(self) -> None:
        self.done.append("started")


@pytest.mark.parametrize(("left", "sent"), [(9, 2), (1, 1), (0, 0)])
def test_a_settles_caller_has_its_own_time_until_each_send_and_from_its_answer(
    monkeypatch: pytest.MonkeyPatch, left: int, sent: int,
) -> None:
    """Finding the front doors, spelling the settle out and reading the answer are
    its caller's work, and nothing is sent once its time is spent."""
    done: list[str] = []

    class Spelling:
        JSONDecodeError = json.JSONDecodeError

        def dumps(self, *args: Any, **kwargs: Any) -> str:
            done.append("spelled")
            return json.dumps(*args, **kwargs)

        def loads(self, *args: Any, **kwargs: Any) -> Any:
            done.append("read")
            return json.loads(*args, **kwargs)

    def answers(request: httpx.Request) -> httpx.Response:
        done.append("sent")
        if done.count("sent") == 1:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json={"Status": "recorded"})

    def front_doors(_budget: float) -> tuple[str, ...]:
        done.append("found")
        return ("10.0.0.1:8080", "10.0.0.2:8080")

    client = fd.FrontDoorClient(front_doors, timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(answers))
    budget = _CallersBudget(done, left)
    monkeypatch.setattr(fd, "json", Spelling())
    if sent == 2:
        assert client.settle(envelope="sealed", charge=1, full=b"{}", money={}, budget=budget).status == "recorded"
    else:
        with pytest.raises(fd.FrontDoorUnavailable):
            client.settle(envelope="sealed", charge=1, full=b"{}", money={}, budget=budget)
    before = done[:len(done) - 3 * sent - (sent == 2)]
    assert set(before) == {"spelled", "found"}
    assert done[len(before):] == ["stopped", "sent", "started"] * sent + ["read"] * (sent == 2)


def test_a_failures_telling_is_its_callers_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the send itself is not: a log that is slow would keep a caller past its budget."""
    done: list[str] = []

    def fails(request: httpx.Request) -> httpx.Response:
        done.append("sent")
        raise httpx.ConnectError("down", request=request)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(fails))
    failed = client._failed
    monkeypatch.setattr(client, "_failed", lambda *args: (done.append("told"), failed(*args)))
    with pytest.raises(fd.FrontDoorUnavailable):
        client.settle(envelope="sealed", charge=1, full=b"{}", money={}, budget=_CallersBudget(done))
    assert done == ["stopped", "sent", "started", "told"]


def test_a_settle_that_its_caller_waits_for_no_more_is_its_callers_time_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker is still at the front door, and what it does there moves nothing."""
    from trusted_router.services.fastpath_marked import Budget

    entered, gate, now = threading.Event(), threading.Event(), [10.0]

    def held(_request: httpx.Request) -> httpx.Response:
        now[0] += 5.0
        entered.set()
        assert gate.wait(HANG_GUARD_SECONDS)
        return httpx.Response(200, json={"Status": "recorded"})

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(held))
    budget = Budget(12.0, lambda: now[0])
    _gives_up_once(monkeypatch, entered)
    try:
        with pytest.raises(fd.FrontDoorUnavailable):
            client.settle(envelope="sealed", charge=1, full=b"{}", money={}, budget=budget)
        assert budget.deadline == 17.0 and not budget.spent()
        now[0] = 17.0
        assert budget.spent()
    finally:
        gate.set()
    _every_permit_comes_back(client)
    assert budget.deadline == 17.0


def test_a_body_that_is_not_json_counts_as_a_failure() -> None:
    client = _client({"10.0.0.1:8080": _Door(raw=b"<html>")})
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b") is None


def test_a_settle_carries_the_charge_and_the_full_record_and_reads_the_owners_decision() -> None:
    door = _Door({"/v1/settle": {"Status": "won", "Kind": "settle", "Charge": 7}})
    client = _client({"10.0.0.1:8080": door})
    got = client.settle(envelope="sealed", charge=7, full=b'{"record":1}', money={"estimate": 9, "charge": 7})
    assert got == fd.Terminal(status="won", kind="settle", charge=7, outcome="", cost=0, cost_known=False)
    sent = door.seen[0][1]
    assert sent == {
        "Envelope": "sealed",
        "Charge": 7,
        "Full": base64.b64encode(b'{"record":1}').decode(),
        "Money": base64.b64encode(b'{"charge":7,"estimate":9}').decode(),
    }
    # Both are Go []byte fields: base64 text that decodes to the bytes sent.
    assert json.loads(base64.b64decode(sent["Money"])) == {"charge": 7, "estimate": 9}
    assert base64.b64decode(sent["Full"]) == b'{"record":1}'
    assert door.content_types == [("/v1/settle", "application/json")]


def test_a_refund_carries_the_envelope() -> None:
    door = _Door({"/v1/refund": {"Status": "recorded"}})
    client = _client({"10.0.0.1:8080": door})
    assert client.refund(envelope="sealed", money={"charge": 0, "estimate": 3}).status == "recorded"
    assert door.seen[0] == ("/v1/refund", {"Envelope": "sealed", "Money": base64.b64encode(b'{"charge":0,"estimate":3}').decode()})
    assert door.content_types == [("/v1/refund", "application/json")]


def test_a_terminal_no_front_door_answers_is_raised_never_dropped() -> None:
    client = _client({"10.0.0.1:8080": _Door()}, down={"10.0.0.1:8080"})
    with pytest.raises(fd.FrontDoorUnavailable):
        client.settle(envelope="sealed", charge=1, full=b"", money={})
    with pytest.raises(fd.FrontDoorUnavailable):
        client.refund(envelope="sealed", money={})


def test_a_malformed_terminal_answer_is_raised() -> None:
    client = _client({"10.0.0.1:8080": _Door({"/v1/settle": {"Charge": "seven"}})})
    with pytest.raises(fd.FrontDoorUnavailable):
        client.settle(envelope="sealed", charge=1, full=b"", money={})


class _Snapshot:
    def __init__(self, rows: list[tuple[str]] | Exception, timeouts: list[float | None]) -> None:
        self.rows = rows
        self.timeouts = timeouts

    def __enter__(self) -> _Snapshot:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute_sql(self, sql: str, timeout: float | None = None) -> list[tuple[str]]:
        assert sql == fd.FAST_PATH_FRONT_DOORS
        self.timeouts.append(timeout)
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


class _Database:
    def __init__(self) -> None:
        self.rows: list[tuple[str]] | Exception = []
        self.reads = 0
        self.timeouts: list[float | None] = []

    def snapshot(self) -> _Snapshot:
        self.reads += 1
        return _Snapshot(self.rows, self.timeouts)


def test_front_doors_are_the_serving_members_read_at_most_once_per_ttl() -> None:
    db = _Database()
    db.rows = [("10.0.0.1:8080",), ("10.0.0.2:8080",)]
    clock = [100.0]
    doors = fd.SpannerFrontDoors(db, clock=lambda: clock[0])
    assert doors(1.5) == ("10.0.0.1:8080", "10.0.0.2:8080")
    assert doors(1.5) == ("10.0.0.1:8080", "10.0.0.2:8080")
    assert db.reads == 1
    # The read is given the call's budget.
    assert db.timeouts == [1.5]
    db.rows = [("10.0.0.3:8080",)]
    clock[0] += fd.FRONT_DOORS_TTL_SECONDS
    assert doors(0.7) == ("10.0.0.3:8080",)
    assert db.reads == 2


def test_a_failed_membership_read_is_not_made_again_when_its_warning_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _Database()
    db.rows = RuntimeError("spanner down")
    doors = fd.SpannerFrontDoors(db, clock=lambda: 0.0)

    def lost(*_args: Any) -> None:
        raise OSError("no room for a line")

    monkeypatch.setattr(fd.logger, "warning", lost)
    with pytest.raises(OSError, match="no room"):
        doors(1.5)
    assert doors(1.5) == () and db.reads == 1


def test_a_membership_read_is_as_old_as_itself_not_as_its_wait() -> None:
    """One that waited for another's read to end counts its own from its start, so
    the next does not read again."""
    db = _Database()
    clock = [31.0]

    class Held:
        """The lock, held by another for 31 seconds."""

        def __enter__(self) -> None:
            clock[0] += 31.0

        def __exit__(self, *_exc: object) -> None:
            return None

    doors = fd.SpannerFrontDoors(db, clock=lambda: clock[0])
    free, doors._lock = doors._lock, Held()  # type: ignore[assignment]
    doors(1.5)
    doors._lock = free
    doors(1.5)
    assert db.reads == 1


def test_a_membership_read_that_fails_keeps_the_last_front_doors() -> None:
    db = _Database()
    db.rows = [("10.0.0.1:8080",)]
    clock = [0.0]
    doors = fd.SpannerFrontDoors(db, clock=lambda: clock[0])
    assert doors(1.5) == ("10.0.0.1:8080",)
    db.rows = RuntimeError("spanner down")
    clock[0] += fd.FRONT_DOORS_TTL_SECONDS
    assert doors(1.5) == ("10.0.0.1:8080",)
    # And a failed read is not retried on every request.
    assert doors(1.5) == ("10.0.0.1:8080",)
    assert db.reads == 2


def test_go_times_with_nanoseconds_and_without_a_zone_are_read_or_refused() -> None:
    assert fd._parse_time("2026-10-14T05:00:00Z") == datetime(2026, 10, 14, 5, 0, tzinfo=UTC)
    assert fd._parse_time("2026-10-14T05:00:00.5Z") == datetime(2026, 10, 14, 5, 0, 0, 500000, tzinfo=UTC)
    assert fd._parse_time("2026-10-14T05:00:00") is None
    assert fd._parse_time("") is None
    assert fd._parse_time(None) is None


_ELIGIBLE: dict[str, Any] = {
    "enabled": True,
    "workspace_id": "ws-1",
    "pilot_workspace_ids": frozenset({"ws-1"}),
    "region": "us-central1",
    "pilot_region_ids": frozenset({"us-central1"}),
    "federated": False,
    "async_shadow": False,
    "monitor_key": False,
    "stream": False,
    "standard_endpoint_pricing": True,
    "credit_funded": True,
    "boot_verified": True,
    "service_tier": None,
    "key_capped": False,
    "budget_strict": False,
    "app_markup": False,
    "records_durable": True,
}


def test_the_narrowest_cohort_is_eligible_and_each_departure_names_itself() -> None:
    assert fd.pilot_reason(**_ELIGIBLE) is None
    for field, value, reason in [
        ("enabled", False, "disabled"),
        ("workspace_id", "ws-2", "workspace"),
        ("region", "us-east4", "region"),
        # The edge's key.federated and workspace.federated,
        # policy.async_settle_shadow and policy.monitor_key (widening PR 5).
        ("federated", True, "federated"),
        ("async_shadow", True, "async_shadow"),
        ("monitor_key", True, "monitor_key"),
        ("stream", True, "stream"),
        ("standard_endpoint_pricing", False, "pricing"),
        ("credit_funded", False, "funding"),
        ("boot_verified", False, "boot"),
        ("service_tier", "priority", "service_tier"),
        ("key_capped", True, "key_cap"),
        ("budget_strict", True, "key_cap"),
        ("app_markup", True, "markup"),
        ("records_durable", False, "records"),
    ]:
        assert fd.pilot_reason(**{**_ELIGIBLE, field: value}) == reason, field


def _key(**fields: Any) -> ApiKey:
    return ApiKey(hash="kh", salt="", secret_hash="", lookup_hash="lh", name="k", label="k",
                  workspace_id="ws-1", creator_user_id=None, **fields)


_KEYS: dict[str, dict[str, Any]] = {
    "no windows": {},
    "enforcing windows": {"limit_daily_microdollars": 1_000, "limit_monthly_microdollars": 9_000},
    "alert-only windows": {"limit_weekly_microdollars": 5_000, "budget_alert_only": True},
    "lifetime cap": {"limit_microdollars": 10_000},
    "lifetime cap with alert-only windows": {
        "limit_microdollars": 10_000, "limit_daily_microdollars": 1_000, "budget_alert_only": True},
    "lifetime cap with enforcing windows": {"limit_microdollars": 10_000, "limit_daily_microdollars": 1_000},
}
# key_capped by mode (e2-key-windows section 5): `alert` covers alert-only
# keys, `enforce` both; a lifetime cap is never covered.
_CAPPED: dict[str, dict[str, bool]] = {
    "no windows": {"off": False, "alert": False, "enforce": False},
    "enforcing windows": {"off": True, "alert": True, "enforce": False},
    "alert-only windows": {"off": True, "alert": False, "enforce": False},
    "lifetime cap": {"off": True, "alert": True, "enforce": True},
    "lifetime cap with alert-only windows": {"off": True, "alert": True, "enforce": True},
    "lifetime cap with enforcing windows": {"off": True, "alert": True, "enforce": True},
}


@pytest.mark.parametrize("mode", ["off", "alert", "enforce"])
@pytest.mark.parametrize("kind", list(_KEYS))
def test_key_capped_is_the_lifetime_cap_or_windows_the_mode_does_not_cover(mode: str, kind: str) -> None:
    capped = fd.pilot_key_capped(mode, _key(**_KEYS[kind]))
    assert capped is _CAPPED[kind][mode]
    assert fd.pilot_reason(**{**_ELIGIBLE, "key_capped": capped}) == ("key_cap" if capped else None)


def test_the_truth_table_covers_each_mode_both_ways() -> None:
    """Every mode keeps some key out, and only `off` keeps every windowed
    key out, so the table above cannot pass vacuously."""
    for mode in ("off", "alert", "enforce"):
        assert any(row[mode] for row in _CAPPED.values()), mode
    windowed = ("enforcing windows", "alert-only windows")
    assert [mode for mode in ("off", "alert", "enforce") if all(_CAPPED[k][mode] for k in windowed)] == ["off"]


@pytest.mark.parametrize(("name", "fields"), [
    # budget_alert_only as Go reads it: a JSON bool, or absent. Python's
    # authorize reads it by truthiness; the edge answers key_shape.
    ("an integer alert flag", {"limit_daily_microdollars": 1_000, "budget_alert_only": 1}),
    ("a string alert flag", {"limit_daily_microdollars": 1_000, "budget_alert_only": "true"}),
    ("a zero alert flag", {"limit_daily_microdollars": 1_000, "budget_alert_only": 0}),
    ("a null alert flag", {"limit_daily_microdollars": 1_000, "budget_alert_only": None}),
    # Each configured limit as an integer in int64; Python's int() reads more.
    ("a string limit", {"limit_daily_microdollars": "1000"}),
    ("a float limit", {"limit_weekly_microdollars": 1000.0}),
    ("a boolean limit", {"limit_monthly_microdollars": True}),
    ("a limit past int64", {"limit_daily_microdollars": 1 << 63}),
    ("one malformed limit beside a good one", {
        "limit_daily_microdollars": 1_000, "limit_weekly_microdollars": "5000", "budget_alert_only": True}),
])
def test_a_key_the_edge_reads_as_key_shape_is_covered_by_no_mode(name: str, fields: dict[str, Any]) -> None:
    for mode in ("off", "alert", "enforce"):
        assert fd.pilot_key_capped(mode, _key(**fields)) is True, (name, mode)
    # Positive control: well-formed windows are covered by enforce.
    assert fd.pilot_key_capped("enforce", _key(limit_daily_microdollars=1_000, limit_weekly_microdollars=5_000)) is False


def test_int64_bounds_are_inclusive() -> None:
    for limit in ((1 << 63) - 1, -(1 << 63), 0):
        assert fd.pilot_key_capped("enforce", _key(limit_daily_microdollars=limit)) is False, limit
    assert fd.pilot_key_capped("enforce", _key(limit_daily_microdollars=-(1 << 63) - 1)) is True


def test_a_mode_outside_the_setting_covers_nothing() -> None:
    windowed = _key(limit_daily_microdollars=1_000, budget_alert_only=True)
    for mode in ("", "OFF", "Alert", "enforcing"):
        assert fd.pilot_key_capped(mode, windowed) is True, mode
    assert fd.pilot_key_capped("", _key()) is False


_GO_MILLISECONDS = {"time.Millisecond": 1, "time.Second": 1000}


def _go_milliseconds(expression: str) -> int:
    """A Go duration literal of the defaults' form, `time.Second` or
    `800 * time.Millisecond`, in whole milliseconds."""
    found = re.fullmatch(r"(?:(\d+) \* )?(time\.Millisecond|time\.Second)", expression.strip())
    assert found, expression
    return int(found.group(1) or 1) * _GO_MILLISECONDS[found.group(2)]


def _front_door_defaults() -> dict[str, int]:
    """The front door's waits as the node's defaults set them
    (fastpath/internal/service/service.go, Defaults), in milliseconds."""
    service = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    found = re.search(r"FrontDoor: frontdoor\.Config\{(.*?)\},\n", service, re.S)
    assert found, "the front door's defaults"
    fields = dict(re.findall(r"(\w+): ([^,]+)", found.group(1)))
    names = ("PublishWait", "PublishMax", "OwnerWait", "PeerWait", "AnswerWithin", "AppendWithin")
    return {name: _go_milliseconds(fields[name]) for name in names}


def test_the_control_plane_waits_longer_than_the_front_door_takes_to_answer() -> None:
    """A call's budget outlasts the front door's answer budget, and the
    connection's allowance with it, so a heartbeat whose owner and peer are
    slow is answered Retry, and a terminal recorded in the drain log, while
    the control plane still waits, and neither counts against its breaker
    (2026-11-02: an owner past its second and then a peer's 0.8 s answered
    after the 1.5 s had passed). Whatever a deploy sets is held to it too."""
    waits = _front_door_defaults()
    # The front door's own composition (frontdoor.New and service_test.go
    # hold it too): a settle's publish share, an owner's and a peer's full
    # waits and the append's time all fit in its answer budget; and a
    # publish run past its share to its longest wait leaves an owner more
    # than half its wait and the append its time, inside the same budget.
    steps = ("PublishWait", "OwnerWait", "PeerWait", "AppendWithin")
    assert waits["AppendWithin"] > 0 and sum(waits[name] for name in steps) < waits["AnswerWithin"]
    assert waits["PublishWait"] <= waits["PublishMax"]
    assert waits["PublishMax"] + waits["OwnerWait"] / 2 + waits["AppendWithin"] < waits["AnswerWithin"]
    default = Settings.model_fields["fastpath_front_door_timeout_seconds"].default
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    deployed = [float(value) for value in re.findall(r"TR_FASTPATH_FRONT_DOOR_TIMEOUT_SECONDS=([0-9.]+)", rollout)]
    connection = round(fd.CONNECT_TIMEOUT_SECONDS * 1000)
    for budget in (default, *deployed):
        assert round(budget * 1000) >= waits["AnswerWithin"] + connection, (budget, waits)


VALID_LEASE_ID = "AbCdEfGhIjKlMnOpQrSt0_"


def test_authorize_parses_valid_lease_id() -> None:
    door = _Door({"/v1/authorize": {**ADMIT, "Lease": VALID_LEASE_ID}})
    client = _client({"10.0.0.1:8080": door})
    got = client.authorize(workspace_id="ws", request="req-lease-1", estimate=42, stream=False, boot=b"boot-1")
    assert got == fd.Admitted(
        envelope="sealed",
        end_of_life=datetime(2026, 10, 14, 5, 0, 0, 123456, tzinfo=UTC),
        lease_id=VALID_LEASE_ID,
    )
    assert client.malformed_lease_ids == 0


def test_authorize_without_lease_id_is_todays_behaviour() -> None:
    door = _Door({"/v1/authorize": dict(ADMIT)})
    client = _client({"10.0.0.1:8080": door})
    got = client.authorize(workspace_id="ws", request="req-lease-absent", estimate=42, stream=False, boot=b"boot-1")
    assert got is not None
    assert got.lease_id is None
    assert client.malformed_lease_ids == 0


@pytest.mark.parametrize(
    "bad_lease",
    [
        "",
        "a" * 21,
        "a" * 23,
        "a" * 21 + "+",
        "a" * 21 + "/",
        "a" * 21 + "=",
        "a" * 21 + " ",
        "a" * 22 + "\n",
        None,
        12345,
        ["a" * 22],
    ],
    ids=[
        "empty",
        "len-21",
        "len-23",
        "plus",
        "slash",
        "padding",
        "space",
        "trailing-newline",
        "null",
        "int",
        "list",
    ],
)
def test_authorize_malformed_lease_id_raises_and_is_counted(
    bad_lease: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    """A present but malformed Lease raises MalformedLeaseId, increments the
    counter, and logs a warning instead of falling back to lease_id=None.

    Replaces the earlier expectation that a malformed Lease was treated as
    absent: malformed-id fallback could write unguarded NULL lease_id rows
    after all writers upgraded and defeat section 4.1's census and backfill.
    """
    door = _Door({"/v1/authorize": {**ADMIT, "Lease": bad_lease}})
    client = _client({"10.0.0.1:8080": door})
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
        with pytest.raises(fd.MalformedLeaseId) as caught:
            client.authorize(workspace_id="ws", request="req-lease-bad", estimate=42, stream=False, boot=b"boot-1")
    assert caught.value.admitted == fd.Admitted(
        envelope="sealed",
        end_of_life=datetime(2026, 10, 14, 5, 0, 0, 123456, tzinfo=UTC),
        lease_id=None,
    )
    assert client.malformed_lease_ids == 1
    assert "malformed lease id" in caplog.text


@pytest.mark.parametrize(
    "bad_answer",
    [
        {"Status": "admitted", "EndOfLife": "2026-10-14T05:00:00Z", "Lease": "bad"},
        {"Status": "admitted", "Envelope": "", "EndOfLife": "2026-10-14T05:00:00Z", "Lease": "bad"},
        {"Status": "admitted", "Envelope": "sealed", "Lease": "bad"},
        {"Status": "admitted", "Envelope": "sealed", "EndOfLife": "not-a-time", "Lease": "bad"},
    ],
    ids=["missing-envelope", "empty-envelope", "missing-eol", "invalid-eol"],
)
def test_authorize_invalid_envelope_or_eol_takes_precedence_over_malformed_lease(
    bad_answer: dict[str, Any],
) -> None:
    """Missing or unusable Envelope/EndOfLife falls back to None before Lease
    is inspected, so MalformedLeaseId is not raised and malformed_lease_ids
    stays zero."""
    door = _Door({"/v1/authorize": bad_answer})
    client = _client({"10.0.0.1:8080": door})
    got = client.authorize(workspace_id="ws", request="req-precedence", estimate=42, stream=False, boot=b"boot-1")
    assert got is None
    assert client.malformed_lease_ids == 0


def _answered(raw: bytes) -> fd.FrontDoorClient:
    """A client whose one front door answers `raw`. It calls on this thread:
    what these tests read is the answer, and a worker's budget is real time."""
    from tests.terminal_corpus.async_v1_answers import _SyncFrontDoorClient

    return _SyncFrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=1.5,
        clock=lambda: 0.0,
        transport=_transport({"10.0.0.1:8080": _Door(raw=raw)}),
    )


@pytest.mark.parametrize("key", ["Charge ", "Later", "\u00e9"])
def test_an_answer_with_a_key_the_gateway_does_not_know_is_refused(key: str) -> None:
    won = {"Status": "won", "Kind": "settle", "Charge": 306}
    assert _answered(json.dumps(won).encode()).refund(envelope="sealed", money={}).charge == 306
    with pytest.raises(fd.FrontDoorUnavailable):
        _answered(json.dumps(won | {key: 306}).encode()).refund(envelope="sealed", money={})
    settled = {"Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "SnapshotSeq": 2}
    assert _answered(json.dumps(settled).encode()).disposition(envelope="sealed").cost == 0
    for wrong in (key, "Kind"):
        with pytest.raises(fd.FrontDoorUnavailable):
            _answered(json.dumps(settled | {wrong: ""}).encode()).disposition(envelope="sealed")


@pytest.mark.parametrize("wrong", [
    {"Status": 1}, {"Kind": 1}, {"Outcome": 1}, {"Kind": "settle", "CostKnown": 1}, {"SnapshotSeq": 1, "Snapshot": []},
    {"SnapshotSeq": 1, "Snapshot": {"counts": [], "endpoint": "e", "charge": 0}},
    {"SnapshotSeq": 1, "Snapshot": {"counts": dict.fromkeys(fd._COUNT_KEYS, 0), "endpoint": 1, "charge": 0}},
])
def test_an_answers_field_of_the_wrong_type_is_refused(wrong: dict[str, Any]) -> None:
    right = {"Status": "won", "Kind": "reap", "Charge": 0, "Outcome": "", "Cost": 0, "CostKnown": False}
    assert _answered(json.dumps(right).encode()).refund(envelope="sealed", money={}).kind == "reap"
    with pytest.raises(fd.FrontDoorUnavailable):
        _answered(json.dumps(right | wrong).encode()).refund(envelope="sealed", money={})


def test_an_answer_is_read_up_to_the_size_go_reads() -> None:
    raw = b'{"Status":"recorded"}'.ljust(4 << 20)
    assert _answered(raw).refund(envelope="sealed", money={}).status == "recorded"
    with pytest.raises(fd.FrontDoorUnavailable):
        _answered(raw + b" ").refund(envelope="sealed", money={})


def test_an_answer_that_does_not_parse_counts_against_its_front_door() -> None:
    door = _Door(raw=b'{"Status":"recorded","Status":"recorded"}')
    client = _client({"10.0.0.1:8080": door})
    for _ in range(fd.BREAKER_THRESHOLD + 1):
        with pytest.raises(fd.FrontDoorUnavailable):
            client.refund(envelope="sealed", money={})
    assert len(door.seen) == fd.BREAKER_THRESHOLD


def test_an_authorizes_and_a_heartbeats_answers_are_read_as_before() -> None:
    twice = b'{"Status":"off","Status":"stale_seq","\\u00e9":1}'
    beat = _answered(twice).heartbeat(envelope="sealed", seq=2, digest=b"", usage=0, running=0, basis=None)
    assert beat.status == "stale_seq"
    admitted = json.dumps(ADMIT).encode().replace(b"{", b'{"Status":"off",', 1)
    assert _answered(admitted).authorize(
        workspace_id="ws", request="r", estimate=1, stream=False, boot=b"boot",
    ) is not None


def test_an_endpoints_ends_are_trimmed_of_the_same_characters_everywhere() -> None:
    """An endpoint the heartbeat's request model let through is one its reap's
    answer may have: what the model trims is what _SPACES says."""
    from trusted_router.schemas import GatewayHeartbeatRequest

    body = {"authorization_id": "a", "seq": 1, "started_at_ms": 0, "usage": {}, "elapsed_ms": 0, "stream": True}
    trimmed = {
        ch for ch in map(chr, range(0x3100))
        if GatewayHeartbeatRequest(**body, selected_endpoint_id="x" + ch).selected_endpoint_id == "x"
    }
    assert trimmed == fd._SPACES


_DIGEST_STD = bytes([
    0xFB, 0xFF, 0xFE, 0x00, 0x01, 0x02, 0x03, 0x04,
    0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C,
    0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14,
    0x15, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x1B, 0x1C,
])
_DIGEST_STD_B64 = "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="
_DIGEST_ZERO = b"\x00" * 32
_DIGEST_ZERO_B64 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


@pytest.mark.parametrize(
    ("answer", "disposition", "want"),
    [
        ({"Status": "won", "Kind": "settle", "Charge": 55}, False, None),
        ({"Status": "won", "Kind": "settle", "Charge": 55, "Digest": _DIGEST_STD_B64}, False, _DIGEST_STD),
        ({"Status": "won", "Kind": "settle", "Charge": 0, "Digest": _DIGEST_ZERO_B64}, False, _DIGEST_ZERO),
        ({"Status": "won", "Kind": "reap", "Charge": 31, "Digest": _DIGEST_STD_B64}, False, _DIGEST_STD),
        ({"Status": "settled", "Outcome": "settled", "Cost": 55, "CostKnown": True, "Digest": _DIGEST_STD_B64}, False, _DIGEST_STD),
        ({"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0, "Digest": _DIGEST_STD_B64}, False, _DIGEST_STD),
        ({"Status": "settled", "Outcome": "settled", "CostKnown": True}, True, None),
        ({"Status": "settled", "Outcome": "settled", "CostKnown": True, "Digest": _DIGEST_STD_B64}, True, _DIGEST_STD),
        ({"Status": "settled", "Outcome": "settled", "CostKnown": True, "Digest": _DIGEST_ZERO_B64}, True, _DIGEST_ZERO),
        ({"Status": "settled", "Outcome": "reaped_snapshot", "CostKnown": True, "SnapshotSeq": 0, "Digest": _DIGEST_STD_B64}, True, _DIGEST_STD),
    ],
)
def test_read_answer_accepts_valid_and_absent_digest(
    answer: dict[str, Any], disposition: bool, want: bytes | None,
) -> None:
    assert fd._read_answer(answer, disposition=disposition).digest == want


@pytest.mark.parametrize(
    "bad_digest",
    [
        None,
        123,
        True,
        [],
        {},
        "",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBka",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGw==",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwd",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw==",
        "-__-AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=",
        "-//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=",
        "+_/+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxx=",
        "+//+AAECAwQFBgcICQoL\nDA0ODxAREhMUFRYXGBkaGxw=",
        "+//+AAECAwQFBgcICQoL\r\nDA0ODxAREhMUFRYXGBkaGxw=",
        " +//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=",
        "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw= ",
        "!//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=",
        "\u00e9//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=",
    ],
)
@pytest.mark.parametrize("disposition", [False, True])
def test_read_answer_refuses_bad_digest_value(bad_digest: Any, disposition: bool) -> None:
    base: dict[str, Any] = (
        {"Status": "settled", "Outcome": "settled", "CostKnown": True}
        if disposition
        else {"Status": "won", "Kind": "settle", "Charge": 55}
    )
    with pytest.raises(ValueError):
        fd._read_answer(base | {"Digest": bad_digest}, disposition=disposition)


@pytest.mark.parametrize(
    ("answer", "disposition"),
    [
        ({"Status": "won", "Kind": "refund", "Charge": 0}, False),
        ({"Status": "won", "Kind": "release", "Charge": 0}, False),
        ({"Status": "won", "Kind": "", "Charge": 0}, False),
        ({"Status": "won", "Kind": "", "Charge": 0, "Outcome": "settled"}, False),
        ({"Status": "won", "Kind": "refund", "Charge": 0, "Outcome": "settled"}, False),
        ({"Status": "won", "Kind": "other", "Charge": 0}, False),
        ({"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}, False),
        ({"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}, False),
        ({"Status": "settled", "Outcome": "pending"}, False),
        ({"Status": "settled", "Outcome": ""}, False),
        ({"Status": "settled", "Kind": "settle", "Outcome": ""}, False),
        ({"Status": "settled", "Outcome": "settle"}, False),
        ({"Status": "recorded"}, False),
        ({"Status": "recorded", "Kind": "settle"}, False),
        ({"Status": "failed"}, False),
        ({"Status": "invalid"}, False),
        ({"Status": "pending"}, False),
        ({"Status": "past_cutoff"}, False),
        ({"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}, True),
        ({"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}, True),
        ({"Status": "settled", "Outcome": "pending"}, True),
        ({"Status": "settled", "Outcome": ""}, True),
        ({"Status": "settled", "Outcome": "settle"}, True),
        ({"Status": "pending"}, True),
        ({"Status": "failed"}, True),
        ({"Status": "invalid"}, True),
        ({"Status": "won"}, True),
        ({"Status": "recorded"}, True),
    ],
)
def test_read_answer_refuses_digest_on_disallowed_context(answer: dict[str, Any], disposition: bool) -> None:
    with pytest.raises(ValueError):
        fd._read_answer(answer | {"Digest": _DIGEST_STD_B64}, disposition=disposition)


@pytest.mark.parametrize(("answer", "disposition"), [
    ({"Status": "won", "Kind": "refund", "Charge": 3}, False),
    ({"Status": "won", "Kind": "release", "Charge": 3}, False),
    ({"Status": "won", "Kind": "refund", "Charge": 0, "Cost": 3}, False),
    *(({"Status": "settled", "Outcome": outcome, "Cost": 3, "CostKnown": True}, disposition)
      for outcome in ("refunded", "released") for disposition in (False, True)),
])
def test_read_answer_refuses_an_amount_for_an_uncharged_end(answer: dict[str, Any], disposition: bool) -> None:
    with pytest.raises(ValueError):
        fd._read_answer(answer, disposition=disposition)
    for name in ("Charge", "Cost"):
        if name in answer:
            answer = {**answer, name: 0}
    assert fd._read_answer(answer, disposition=disposition).charge == 0


def test_frontdoor_client_exposes_and_refuses_digest() -> None:
    won = json.dumps({"Status": "won", "Kind": "settle", "Charge": 55, "Digest": _DIGEST_STD_B64}).encode()
    assert _answered(won).settle(envelope="sealed", charge=55, full=b"{}", money={}).digest == _DIGEST_STD
    assert _answered(won).refund(envelope="sealed", money={}).digest == _DIGEST_STD
    disp = json.dumps({"Status": "settled", "Outcome": "settled", "Cost": 55, "CostKnown": True, "Digest": _DIGEST_STD_B64}).encode()
    assert _answered(disp).disposition(envelope="sealed").digest == _DIGEST_STD
    for bad in (
        b'{"Status":"won","Kind":"settle","Charge":55,"digest":"' + _DIGEST_STD_B64.encode() + b'"}',
        b'{"Status":"won","Kind":"settle","Charge":55,"Digest":"' + _DIGEST_STD_B64.encode() + b'","Digest":"' + _DIGEST_STD_B64.encode() + b'"}',
        b'{"Status":"won","Kind":"settle","Charge":55,"Digest":"-__-AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="}',
    ):
        with pytest.raises(ValueError):
            fd._read_answer(fd._strict_json(bad), disposition=False)
        with pytest.raises(fd.FrontDoorUnavailable):
            _answered(bad).settle(envelope="sealed", charge=55, full=b"{}", money={})


_HB_DEADLINE = "2026-10-14T05:00:30.123456789Z"
_HB_DEADLINE_DT = datetime(2026, 10, 14, 5, 0, 30, 123456, tzinfo=UTC)
_HB_COUNTS = {
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 2,
    "input_tokens": 100,
    "output_tokens": 10,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 3,
}


def test_heartbeat_without_tell_sends_unchanged_bytes_and_ignores_hold() -> None:
    """With neither Tell nor Check, the request omits both members and any Hold
    in the answer is ignored even when malformed."""
    raw_seen: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        raw_seen.append(request.content)
        return httpx.Response(200, json={
            "Status": "accepted",
            "Deadline": _HB_DEADLINE,
            "Hold": "malformed-but-ignored",
        })

    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )
    digest = b"\x02" * 32
    got = client.heartbeat(
        envelope="sealed",
        seq=1,
        digest=digest,
        usage=110,
        running=120,
        basis=b"{}",
        counts=_HB_COUNTS,
        endpoint="anthropic/test",
    )
    assert got == fd.HeartbeatAnswer(status="accepted", deadline=_HB_DEADLINE_DT, resent=False, hold=None)
    expected = json.dumps({
        "Envelope": "sealed",
        "GatewaySeq": 1,
        "Hash": base64.b64encode(digest).decode("ascii"),
        "Usage": 110,
        "Running": 120,
        "Basis": base64.b64encode(b"{}").decode("ascii"),
        "Counts": _HB_COUNTS,
        "Endpoint": "anthropic/test",
    }, separators=(",", ":")).encode("utf-8")
    assert raw_seen == [expected]

    stale = _answered(json.dumps({"Status": "stale", "Hold": {"Before": -1}}).encode()).heartbeat(
        envelope="sealed", seq=2, digest=digest, usage=110, running=120, basis=None,
    )
    assert stale == fd.HeartbeatAnswer(status="stale", deadline=None, resent=False, hold=None)


def test_heartbeat_with_tell_sends_tell_and_parses_hold() -> None:
    door = _Door({"/v1/heartbeat": {
        "Status": "accepted",
        "Deadline": _HB_DEADLINE,
        "Hold": {"Before": 1, "Counts": _HB_COUNTS, "Endpoint": "anthropic/test"},
    }})
    got = _client({"10.0.0.1:8080": door}).heartbeat(
        envelope="sealed",
        seq=2,
        digest=b"\x03" * 32,
        usage=110,
        running=120,
        basis=None,
        counts=_HB_COUNTS,
        endpoint="anthropic/test",
        tell=True,
    )
    assert got == fd.HeartbeatAnswer(
        status="accepted",
        deadline=_HB_DEADLINE_DT,
        resent=False,
        hold=fd.HeldHold(before=1, rule=None, counts=_HB_COUNTS, endpoint="anthropic/test"),
    )
    [(_path, sent)] = door.seen
    assert sent["Tell"] is True and "Check" not in sent

    no_kept = _answered(json.dumps({
        "Status": "accepted", "Deadline": _HB_DEADLINE, "Hold": {"Before": 0},
    }).encode()).heartbeat(
        envelope="sealed", seq=1, digest=b"\x03" * 32, usage=0, running=0, basis=b"{}", tell=True,
    )
    assert no_kept.hold == fd.HeldHold(before=0)

    for raw_answer, expected_hold in (
        ({"Status": "stale", "Deadline": "0001-01-01T00:00:00Z", "Hold": {"Before": 3, "Rule": "stale_seq"}},
         fd.HeldHold(before=3, rule="stale_seq")),
        ({"Status": "rejected", "Hold": {"Before": 2, "Rule": "endpoint_mismatch"}},
         fd.HeldHold(before=2, rule="endpoint_mismatch")),
        ({"Status": "rejected", "Hold": {"Before": 2, "Rule": "usage_regression"}},
         fd.HeldHold(before=2, rule="usage_regression")),
        ({"Status": "rejected", "Hold": {"Before": 2}}, fd.HeldHold(before=2)),
        ({"Status": "rejected"}, None),
        ({"Status": "decided", "Deadline": "0001-01-01T00:00:00Z"}, None),
        ({"Status": "deadline_passed"}, None),
        ({"Status": "invalid"}, None),
    ):
        ans = _answered(json.dumps(raw_answer).encode()).heartbeat(
            envelope="sealed", seq=2, digest=b"\x03" * 32, usage=1, running=1, basis=None, tell=True,
        )
        assert ans == fd.HeartbeatAnswer(status=raw_answer["Status"], deadline=None, hold=expected_hold)

    # A retry with tell=True resends with Tell intact and parses Hold on the resend.
    seen_retry: list[dict[str, Any]] = []
    answers = [
        {"Status": "retry"},
        {"Status": "accepted", "Deadline": _HB_DEADLINE, "Hold": {"Before": 0, "Counts": _HB_COUNTS, "Endpoint": "anthropic/test"}},
    ]

    def handle_retry(request: httpx.Request) -> httpx.Response:
        seen_retry.append(json.loads(request.content))
        return httpx.Response(200, json=answers[len(seen_retry) - 1])

    clock = [0.0]
    retry_client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        transport=httpx.MockTransport(handle_retry),
    )
    resent = retry_client.heartbeat(
        envelope="sealed", seq=1, digest=b"\x03" * 32, usage=110, running=120, basis=b"{}", tell=True,
    )
    assert resent.resent is True and resent.hold == fd.HeldHold(before=0, counts=_HB_COUNTS, endpoint="anthropic/test")
    assert len(seen_retry) == 2 and seen_retry[0] == seen_retry[1] and seen_retry[0]["Tell"] is True


def test_check_heartbeat_sends_check_once_without_resend_basis_or_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    door = _Door({"/v1/heartbeat": {
        "Status": "rejected",
        "Deadline": "0001-01-01T00:00:00Z",
        "Hold": {"Before": 4, "Rule": "usage_regression"},
    }})
    client = _client({"10.0.0.1:8080": door})
    digest = b"\x04" * 32
    got = client.check_heartbeat(
        envelope="sealed",
        seq=5,
        digest=digest,
        usage=110,
        counts=_HB_COUNTS,
        endpoint="anthropic/test",
        row={"Admission": "adm", "Unmarked": True},
    )
    assert got == fd.HeartbeatAnswer(
        status="rejected",
        deadline=None,
        resent=False,
        hold=fd.HeldHold(before=4, rule="usage_regression"),
    )
    assert door.seen == [("/v1/heartbeat", {
        "Envelope": "sealed",
        "GatewaySeq": 5,
        "Hash": base64.b64encode(digest).decode("ascii"),
        "Usage": 110,
        "Running": 0,
        "Check": True,
        "EchoGranted": True,
        "Counts": _HB_COUNTS,
        "Endpoint": "anthropic/test",
        "Row": {"Admission": "adm", "Unmarked": True},
    })]

    # Seq 1 omits EchoGranted, and an accepted check carries no deadline (omitted or Go zero time).
    for answer in (
        {"Status": "accepted", "Hold": {"Before": 0}},
        {"Status": "accepted", "Deadline": "0001-01-01T00:00:00Z", "Hold": {"Before": 0}},
    ):
        seq1_door = _Door({"/v1/heartbeat": answer})
        got1 = _client({"10.0.0.1:8080": seq1_door}).check_heartbeat(
            envelope="sealed", seq=1, digest=digest, usage=0,
        )
        assert got1 == fd.HeartbeatAnswer(status="accepted", deadline=None, hold=fd.HeldHold(before=0))
        assert "EchoGranted" not in seq1_door.seen[0][1] and "Basis" not in seq1_door.seen[0][1]

    # Retry on a check is never resent.
    retry_door = _Door({"/v1/heartbeat": {"Status": "retry"}})
    retry_got = _client({"10.0.0.1:8080": retry_door}).check_heartbeat(
        envelope="sealed", seq=2, digest=digest, usage=0,
    )
    assert retry_got == fd.HeartbeatAnswer(status="retry", deadline=None, resent=False, hold=None)
    assert len(retry_door.seen) == 1

    # Unpaired counts or endpoint raises ValueError without sending.
    for counts, endpoint in ((_HB_COUNTS, None), (None, "anthropic/test")):
        with pytest.raises(ValueError, match="or neither"):
            client.check_heartbeat(
                envelope="sealed", seq=2, digest=digest, usage=0, counts=counts, endpoint=endpoint,
            )

    # Uses heartbeat permits (not authorize permits) and enforces the budget.
    for _ in range(fd.WORKERS):
        assert client._permits.acquire(blocking=False)
    try:
        assert client.check_heartbeat(envelope="sealed", seq=2, digest=digest, usage=0).status == "rejected"
    finally:
        for _ in range(fd.WORKERS):
            client._permits.release()
    for _ in range(fd.HEARTBEAT_WORKERS):
        assert client._heartbeat_permits.acquire(blocking=False)
    before = len(door.seen)
    try:
        with pytest.raises(fd.FrontDoorUnavailable):
            client.check_heartbeat(envelope="sealed", seq=2, digest=digest, usage=0)
        assert len(door.seen) == before
    finally:
        for _ in range(fd.HEARTBEAT_WORKERS):
            client._heartbeat_permits.release()

    entered, release = threading.Event(), threading.Event()

    def stalled(_request: httpx.Request) -> httpx.Response:
        entered.set()
        assert release.wait(HANG_GUARD_SECONDS)
        return httpx.Response(200, json={"Status": "accepted", "Hold": {"Before": 1}})

    budgets = _gives_up_once(monkeypatch, entered)
    slow_client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=0.75,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(stalled),
    )
    try:
        with pytest.raises(fd.FrontDoorUnavailable):
            slow_client.check_heartbeat(envelope="sealed", seq=2, digest=digest, usage=0)
        assert budgets == [pytest.approx(0.75)]
    finally:
        release.set()
        for _ in range(fd.HEARTBEAT_WORKERS):
            assert slow_client._heartbeat_permits.acquire(timeout=HANG_GUARD_SECONDS)
        for _ in range(fd.HEARTBEAT_WORKERS):
            slow_client._heartbeat_permits.release()


@pytest.mark.parametrize(("status", "hold"), [
    *(("rejected", hold) for hold in (
        None, "wrong", 12, [], True, {}, {"Rule": "usage_regression"},
        {"Before": -1}, {"Before": True}, {"Before": "1"}, {"Before": 1.0}, {"Before": None}, {"Before": 1 << 63},
        {"Before": 1, "Rule": "unknown"}, {"Before": 1, "Rule": ""}, {"Before": 1, "Rule": "usage_exceeds_cap"},
        {"Before": 1, "Rule": None}, {"Before": 1, "Rule": 7}, {"Before": 1, "Rule": "stale_seq"},
    )),
    ("stale", {"Before": 1}),
    ("stale", {"Before": 1, "Rule": "endpoint_mismatch"}),
    ("accepted", {"Before": 1, "Rule": "stale_seq"}),
    ("accepted", {"Before": 1, "Rule": "usage_regression"}),
    *((status, {"Before": 1}) for status in ("decided", "deadline_passed", "invalid", "busy")),
    *(("accepted", {"Before": 1, **kept}) for kept in (
        {"Counts": {k: v for k, v in _HB_COUNTS.items() if k != "reasoning_tokens"}, "Endpoint": "anthropic/test"},
        {"Counts": {**_HB_COUNTS, "extra": 0}, "Endpoint": "anthropic/test"},
        {"Counts": {**_HB_COUNTS, "input_tokens": -1}, "Endpoint": "anthropic/test"},
        {"Counts": {**_HB_COUNTS, "input_tokens": True}, "Endpoint": "anthropic/test"},
        {"Counts": _HB_COUNTS},
        {"Endpoint": "anthropic/test"},
        {"Counts": _HB_COUNTS, "Endpoint": " anthropic/test"},
        {"Counts": _HB_COUNTS, "Endpoint": ""},
        {"Counts": _HB_COUNTS, "Endpoint": 1},
        {"Counts": None, "Endpoint": None},
    )),
])
def test_a_hold_that_cannot_be_read_changes_nothing_else_of_the_answer(status: str, hold: Any) -> None:
    raw = json.dumps({"Status": status, "Deadline": _HB_DEADLINE, "Hold": hold}).encode()
    got = _answered(raw).heartbeat(
        envelope="sealed", seq=2, digest=b"\x05" * 32, usage=1, running=1, basis=None, tell=True,
    )
    assert got == fd.HeartbeatAnswer(status=status, deadline=_HB_DEADLINE_DT if status == "accepted" else None)
    checked = _answered(raw).check_heartbeat(envelope="sealed", seq=2, digest=b"\x05" * 32, usage=1)
    assert checked == fd.HeartbeatAnswer(status=status, deadline=None)


def test_an_answer_to_a_check_that_says_no_status_is_none() -> None:
    for raw in (b"not json", b"[]", b"{}", b'{"Status":""}', b'{"Status":7,"Hold":{"Before":1}}'):
        with pytest.raises(fd.FrontDoorUnavailable):
            _answered(raw).check_heartbeat(envelope="sealed", seq=2, digest=b"\x05" * 32, usage=1)


_DOOR_AUTH_SAMPLE = "test-internal-gateway-token"
# Pinned in fastpath/internal/frontdoor/http_test.go as well so Python and Go cannot drift apart.
_DOOR_AUTH_EXPECTED = "dd57132c35b632e042c99e964bcb13ad695d6d6f60b610da56ff542651743faf"


def test_door_credential_matches_go_vector() -> None:
    assert fd.door_credential(_DOOR_AUTH_SAMPLE) == _DOOR_AUTH_EXPECTED
    assert fd.door_credential("") == ""
    assert fd.door_credential(None) == ""
    assert fd.door_credential(_DOOR_AUTH_SAMPLE) != _DOOR_AUTH_SAMPLE


def _all_public_method_calls(client: fd.FrontDoorClient) -> list[tuple[str, Any]]:
    """Invoke every public HTTP-calling method of FrontDoorClient."""
    digest = b"\x05" * 32
    return [
        ("authorize", lambda: client.authorize(workspace_id="ws", request="r", estimate=10, stream=False, boot=b"b")),
        ("settle", lambda: client.settle(envelope="sealed", charge=10, full=b"{}", money={"charge": 10})),
        ("refund", lambda: client.refund(envelope="sealed", money={"charge": 0})),
        ("heartbeat", lambda: client.heartbeat(
            envelope="sealed", seq=1, digest=digest, usage=1, running=1, basis=b"{}",
        )),
        ("check_heartbeat", lambda: client.check_heartbeat(envelope="sealed", seq=2, digest=digest, usage=1)),
        ("disposition", lambda: client.disposition(envelope="sealed")),
    ]


_OK_ANSWERS: dict[str, dict[str, Any]] = {
    "/v1/authorize": ADMIT,
    "/v1/settle": {"Status": "won", "Kind": "settle", "Charge": 10},
    "/v1/refund": {"Status": "won", "Kind": "refund", "Charge": 0},
    "/v1/heartbeat": {"Status": "accepted", "Deadline": _HB_DEADLINE},
    "/v1/disposition": {"Status": "pending"},
}


def test_every_public_method_sends_door_credential_when_configured_and_omits_it_without_one() -> None:
    public_methods = sorted(
        name for name, _obj in inspect.getmembers(fd.FrontDoorClient, predicate=inspect.isfunction)
        if not name.startswith("_") and name != "close"
    )
    cred = fd.door_credential(_DOOR_AUTH_SAMPLE)

    for given_cred in (cred, None, ""):
        seen: list[tuple[str, list[str], str | None]] = []

        def handle(
            request: httpx.Request,
            recorded: list[tuple[str, list[str], str | None]] = seen,
        ) -> httpx.Response:
            recorded.append((
                request.url.path,
                request.headers.get_list(fd.DOOR_HEADER),
                request.headers.get("content-type"),
            ))
            return httpx.Response(200, json=_OK_ANSWERS[request.url.path])

        client = fd.FrontDoorClient(
            lambda _budget: ("10.0.0.1:8080",),
            timeout_seconds=HANG_GUARD_SECONDS,
            clock=lambda: 0.0,
            transport=httpx.MockTransport(handle),
            credential=given_cred,
        )
        try:
            calls = _all_public_method_calls(client)
            assert sorted(name for name, _ in calls) == public_methods
            for _name, invoke in calls:
                invoke()
        finally:
            client.close()

        assert len(seen) == len(public_methods)
        want_hdr = [cred] if given_cred else []
        for path, got_hdr, content_type in seen:
            assert got_hdr == want_hdr, (given_cred, path, got_hdr)
            assert content_type == "application/json", (path, content_type)


def test_new_front_door_wires_derived_credential_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes.internal import gateway

    monkeypatch.setattr(gateway, "STORE", SimpleNamespace(_database=object()))
    with_token = gateway._new_front_door(Settings(internal_gateway_token=_DOOR_AUTH_SAMPLE))
    without_token = gateway._new_front_door(Settings(internal_gateway_token=None))
    empty_token = gateway._new_front_door(Settings(internal_gateway_token=""))
    assert with_token is not None and without_token is not None and empty_token is not None
    try:
        assert with_token._client.headers.get_list(fd.DOOR_HEADER) == [_DOOR_AUTH_EXPECTED]
        assert fd.DOOR_HEADER not in without_token._client.headers
        assert fd.DOOR_HEADER not in empty_token._client.headers
    finally:
        with_token.close()
        without_token.close()
        empty_token.close()


def test_401_on_every_call_falls_back_as_unreachable_and_trips_breaker() -> None:
    from trusted_router.services import fastpath_heartbeat, fastpath_marked, fastpath_settle

    # Single front door returning 401 {} for every call.
    seen_401: list[str] = []

    def handle_401(request: httpx.Request) -> httpx.Response:
        seen_401.append(request.url.path)
        return httpx.Response(401, content=b"{}", headers={"Content-Type": "application/json"})

    clock = [0.0]
    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: clock[0],
        transport=httpx.MockTransport(handle_401),
        credential=_DOOR_AUTH_EXPECTED,
    )
    try:
        # Advance clock past cooldown between checks so every call actually hits the 401 door.
        assert client.authorize(workspace_id="ws", request="r", estimate=10, stream=False, boot=b"b") is None
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        with pytest.raises(fd.FrontDoorUnavailable):
            client.settle(envelope="sealed", charge=10, full=b"{}", money={"charge": 10})
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        with pytest.raises(fd.FrontDoorUnavailable):
            client.refund(envelope="sealed", money={"charge": 0})
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        before_hb = len(seen_401)
        with pytest.raises(fd.FrontDoorUnavailable):
            client.heartbeat(envelope="sealed", seq=1, digest=b"\x05" * 32, usage=1, running=1, basis=b"{}")
        # 401 is not retry, so heartbeat sends once rather than resending.
        assert len(seen_401) == before_hb + 1
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        with pytest.raises(fd.FrontDoorUnavailable):
            client.check_heartbeat(envelope="sealed", seq=2, digest=b"\x05" * 32, usage=1)
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        with pytest.raises(fd.FrontDoorUnavailable):
            client.disposition(envelope="sealed")
        assert client._breakers["10.0.0.1:8080"].failures >= 1

        # Verify caller-level outcomes on 401 match no-front-door paths.
        auth: Any = SimpleNamespace(
            id="gwa-401",
            workspace_id="ws-1",
            key_hash="kh",
            credit_reservation_id="res-1",
            idempotency_key=None,
            idempotency_fingerprint=None,
            estimated_microdollars=100,
            fastpath_envelope="sealed",
            fastpath_end_of_life="2026-10-14T05:00:00Z",
            lease_id="abcdefghijklmnopqrstuv",
            lease_mark=None,
            settled=False,
            stage_d_boot_kid="boot-1",
        )
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        with pytest.raises(fastpath_settle.Undecided, match="settle: no front door answered"):
            fastpath_settle.forward_terminal(
                client, auth, success=True, charge=50, generation=None, full=b"{}",
            )
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        with pytest.raises(fastpath_settle.Undecided, match="refund: no front door answered"):
            fastpath_settle.forward_terminal(client, auth, success=False, charge=0, generation=None)
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        forwarded = fastpath_heartbeat.forward(
            client, auth, seq=2, digest=b"\x05" * 32,
            counts={"input_tokens": 1, "output_tokens": 1}, running=5, selected_endpoint_id="ep-1",
        )
        assert forwarded == fastpath_heartbeat.Forwarded()
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        extended: list[str] = []

        def extend_expiry(rid: str, _exp: Any) -> bool:
            extended.append(rid)
            return True

        fake_store = SimpleNamespace(
            get_gateway_authorization=lambda _aid: auth,
            extend_reservation_expiry=extend_expiry,
        )
        assert fastpath_settle.reconcile_reaped(
            client, fake_store, auth.id, now=datetime(2026, 10, 14, 4, 0, tzinfo=UTC), grace_seconds=300,
        ) == fastpath_settle.RECONCILED_PENDING
        assert extended == ["res-1"]
        clock[0] += fd.BREAKER_COOLDOWN_SECONDS
        auth.lease_mark = "v1"
        assert fastpath_marked.as_decided(client, auth) is auth
    finally:
        client.close()

    # With two front doors, a 401 on the first falls over to the second and opens its breaker.
    bad_hits = 0
    good_hits = 0

    def handle_mixed(request: httpx.Request) -> httpx.Response:
        nonlocal bad_hits, good_hits
        if request.url.netloc == b"10.0.0.1:8080":
            bad_hits += 1
            return httpx.Response(401, content=b"{}", headers={"Content-Type": "application/json"})
        good_hits += 1
        return httpx.Response(200, json=_OK_ANSWERS[request.url.path])

    clock2 = [0.0]
    mixed = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080", "10.0.0.2:8080"),
        timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: clock2[0],
        transport=httpx.MockTransport(handle_mixed),
        credential=_DOOR_AUTH_EXPECTED,
    )
    try:
        for _ in range(2 * fd.BREAKER_THRESHOLD):
            assert mixed.authorize(workspace_id="ws", request="r", estimate=10, stream=False, boot=b"b") is not None
        assert bad_hits == fd.BREAKER_THRESHOLD
        assert good_hits == 2 * fd.BREAKER_THRESHOLD
        # Disposition also falls over on 401 and succeeds on the healthy door.
        assert mixed.disposition(envelope="sealed").status == fd.PENDING
        assert bad_hits == fd.BREAKER_THRESHOLD
    finally:
        mixed.close()


def test_door_credential_never_appears_in_repr_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    cred = fd.door_credential(_DOOR_AUTH_SAMPLE)
    mode = ["ok"]

    def handle(request: httpx.Request) -> httpx.Response:
        if mode[0] == "401":
            return httpx.Response(401, content=b"{}", headers={"Content-Type": "application/json"})
        if mode[0] == "502":
            return httpx.Response(502, content=b"owner unreachable")
        if mode[0] == "err":
            raise httpx.ConnectError("down", request=request)
        if mode[0] == "badjson":
            return httpx.Response(200, content=b"not json")
        return httpx.Response(200, json=_OK_ANSWERS[request.url.path])

    clock = [0.0]
    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: clock[0],
        transport=httpx.MockTransport(handle),
        credential=cred,
    )
    try:
        for text in (repr(client), str(client), repr(client._client), str(client._client)):
            assert cred not in text
            assert _DOOR_AUTH_SAMPLE not in text

        with caplog.at_level(logging.DEBUG):
            for current_mode in ("ok", "401", "502", "err", "badjson"):
                mode[0] = current_mode
                clock[0] += fd.BREAKER_COOLDOWN_SECONDS
                for _name, invoke in _all_public_method_calls(client):
                    clock[0] += fd.BREAKER_COOLDOWN_SECONDS
                    try:
                        invoke()
                    except fd.FrontDoorUnavailable:
                        pass
    finally:
        client.close()

    assert caplog.records, "expected log records to inspect"
    for record in caplog.records:
        rendered = record.getMessage()
        for forbidden in (cred, _DOOR_AUTH_SAMPLE):
            assert forbidden not in rendered
            assert forbidden not in str(record.msg)
            assert forbidden not in str(record.args)
            if record.exc_text:
                assert forbidden not in record.exc_text
