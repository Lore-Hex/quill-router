"""An authorize works no longer than its caller waits for the answer.

A gateway waits 28 seconds for all its tries of one authorize together, and a
try may take the whole billing budget of 20. The second try after such a first
one has some seven seconds left, which it tells in ``X-TR-Time-Left-Ms``. A
hold made after them is used by no request and given back by none.

The requests go through the whole application, and the transactions of the
tests at the commit through the real Spanner client's Session and Transaction,
all on one clock that is moved by hand.
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import grpc
import httpx
import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import Aborted, DeadlineExceeded, ServiceUnavailable
from google.api_core.retry import retry_base, retry_unary
from google.cloud.spanner_v1 import CommitRequest, SpannerClient
from google.cloud.spanner_v1 import param_types as spanner_param_types
from google.cloud.spanner_v1._helpers import _parse_value_pb
from google.cloud.spanner_v1.services.spanner.transports import SpannerGrpcTransport
from google.cloud.spanner_v1.types import (
    CommitResponse,
    PartialResultSet,
    ResultSetMetadata,
    StructType,
    Transaction,
)
from starlette.requests import Request

from tests.fakes.spanner import _FakeTransaction
from tests.test_fastpath_leased_own_row import (
    _HARNESSES,
    ADMIT,
    ENCLAVE_KEY,
    _harness_assertions_hold,
    _install_door,
    _pilot,
    _SdkDatabase,
    seeded,
)
from tests.test_gateway_authorize_spanner_operations import (
    _seed_typed_gateway_store,
    fixed_operation_catalog,
)
from trusted_router import authorize_time_left, storage_gcp_io
from trusted_router.auth import settings_from_request
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import managed_key_cutovers
from trusted_router.storage_gcp_io import shared_rpc_budget_remaining, spanner_rpc_until

__all__ = ["_harness_assertions_hold", "fixed_operation_catalog", "seeded"]

PATHS = ["/internal/gateway/authorize", "/v1/internal/gateway/authorize"]


class Clock:
    """The one clock that the application and the storage read, moved by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    made = Clock()
    for module in (authorize_time_left, storage_gcp_io):
        monkeypatch.setattr(module, "time", made)
    return made


def _app(settings: Settings | None = None, **options: Any) -> TestClient:
    app = create_app(
        settings or Settings(environment="test", **options), configure_store_arg=False, init_observability=False,
    )
    return TestClient(app)


def _post(client: TestClient, key_hash: str, *told: str, path: str = PATHS[0], **more: str) -> httpx.Response:
    body = {
        "api_key_hash": key_hash, "model": "anthropic/claude-haiku-4.5", "estimated_input_tokens": 100,
        "max_output_tokens": 100, "stream": False, "route_type": "chat.completions",
    }
    headers = [("X-TR-Time-Left-Ms", value) for value in told]
    return client.post(path, json=body | more, headers=[*headers, ("X-TR-Boot-Auth", "kid=boot-own-row,sig=x")])


def _record_budgets(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """What each authorize has left of the storage's budget as it begins."""
    seen: list[float | None] = []

    def work(*_args: Any) -> dict[str, Any]:
        seen.append(shared_rpc_budget_remaining())
        return {"data": {}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync_impl", work)
    return seen


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("told", "budget"),
    [
        # Nobody says: the billing budget, as ever.
        ((), 20.0),
        # A first try, and the last value that leaves the budget whole.
        (("28000",), 20.0),
        (("20500",), 20.0),
        (("20499",), 19.999),
        # A second try after a first that took it all.
        (("7500",), 7.0),
        (("501",), 0.001),
        (("500",), 0.0),
        (("0",), 0.0),
        (("007500",), 7.0),
        (("999999",), 20.0),
        # What is no number of milliseconds, or not one, says nothing.
        (("0007500",), 20.0),
        (("",), 20.0),
        (("-1",), 20.0),
        (("+7500",), 20.0),
        (("7.5",), 20.0),
        (("7500ms",), 20.0),
        (("1e3",), 20.0),
        (("7500", "7500"), 20.0),
    ],
)
def test_the_work_ends_before_the_caller_stops_waiting(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, told: tuple[str, ...], budget: float, path: str
) -> None:
    seen = _record_budgets(monkeypatch)
    client = _app()
    assert _post(client, "key", *told, path=path).status_code == 200
    # The next request has its own time.
    assert _post(client, "key", path=path).status_code == 200
    assert seen == [pytest.approx(budget, abs=1e-6), pytest.approx(20.0, abs=1e-6)]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("waits_for", ["a worker for the settings", "its body", "a worker for the work"])
def test_the_callers_time_runs_from_the_requests_arrival(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, waits_for: str, path: str
) -> None:
    seen = _record_budgets(monkeypatch)
    client = _app()
    settings = client.app.state.settings  # type: ignore[attr-defined]
    if waits_for == "a worker for the settings":

        def queued() -> Settings:
            clock.now += 3
            return settings

        client.app.dependency_overrides[settings_from_request] = queued  # type: ignore[attr-defined]
    elif waits_for == "its body":
        arrives = [3.0]
        read = Request.body

        async def slow(self: Request) -> bytes:
            clock.now += arrives.pop() if arrives else 0
            return await read(self)

        monkeypatch.setattr(Request, "body", slow)
    else:
        dispatch = gateway.run_in_threadpool

        async def late(*args: Any, **kwargs: Any) -> Any:
            clock.now += 3
            return await dispatch(*args, **kwargs)

        monkeypatch.setattr(gateway, "run_in_threadpool", late)
    assert _post(client, "key", "7500", path=path).status_code == 200
    assert seen == [pytest.approx(4.0)]


def test_a_read_after_the_hold_has_the_same_time(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    def work(*_args: Any) -> dict[str, Any]:
        clock.now += 4
        return {"data": {}}

    after: list[float | None] = []

    def decisions(*_args: Any) -> dict[str, str]:
        after.append(shared_rpc_budget_remaining())
        return {"minimax": "unavailable"}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync_impl", work)
    monkeypatch.setattr(managed_key_cutovers, "decisions", decisions)
    client = _app(managed_key_generations={"minimax": "0" * 64})
    assert _post(client, "key", "7500").json()["data"]["managed_key_cutovers"] == {"minimax": "unavailable"}
    assert after == [pytest.approx(3.0)]


def test_a_request_whose_arrival_nobody_noted_counts_from_now(clock: Clock) -> None:
    request = Request({"type": "http", "headers": [(b"x-tr-time-left-ms", b"7500")]})
    assert authorize_time_left.caller_waits_until(request) == pytest.approx(clock.now + 7)


def test_an_earlier_deadline_stands(clock: Clock) -> None:
    with spanner_rpc_until(clock.now + 5):
        with spanner_rpc_until(clock.now + 9):
            assert shared_rpc_budget_remaining() == pytest.approx(5)
        with spanner_rpc_until(None):
            assert shared_rpc_budget_remaining() == pytest.approx(5)
        with pytest.raises(ValueError, match="its own"):
            with spanner_rpc_until(clock.now + 3):
                assert shared_rpc_budget_remaining() == pytest.approx(3)
                raise ValueError("its own")
        assert shared_rpc_budget_remaining() == pytest.approx(5)
    assert shared_rpc_budget_remaining() is None


@pytest.mark.parametrize(
    ("told", "contended", "made"),
    [
        # The row is another's for six of the seven seconds: still in time.
        (("7500",), 6.0, True),
        # For seven: nobody waits any more, and no hold is made.
        (("7500",), 7.0, False),
        # The same for a caller that waits longer, or doesn't say.
        (("28000",), 7.0, True),
        ((), 7.0, True),
        ((), 20.0, False),
        # Told that nothing is left, it doesn't begin.
        (("400",), 0.0, False),
    ],
)
def test_no_hold_is_made_that_nobody_waits_for(
    fixed_operation_catalog: None,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    told: tuple[str, ...],
    contended: float,
    made: bool,
) -> None:
    _store, database, key = _seed_typed_gateway_store()
    run = database.run_in_transaction  # type: ignore[attr-defined]
    waits = [contended] if contended else []

    def contended_run(*args: Any, **kwargs: Any) -> Any:
        if waits:
            clock.now += waits.pop()
            raise Aborted("the row is another transaction's")
        return run(*args, **kwargs)

    monkeypatch.setattr(database, "run_in_transaction", contended_run)
    client = _app(gateway_authorize_max_in_flight_per_key=1)
    answer = _post(client, key.hash, *told)  # type: ignore[attr-defined]
    if made:
        assert answer.status_code == 200, answer.text
    else:
        # It may be tried again.
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
        assert database.reservations == {}  # type: ignore[attr-defined]
        # The key's one place among those under way is free: the next goes through.
        answer = _post(client, key.hash, "28000")  # type: ignore[attr-defined]
        assert answer.status_code == 200, answer.text
    assert list(database.reservations) == [answer.json()["data"]["credit_reservation_id"]]  # type: ignore[attr-defined]


class _ReadingSdkDatabase(_SdkDatabase):
    """The same client for a transaction that reads first: whether the request
    was made before, which it was not."""

    def _execute_streaming_sql(self, **kwargs: Any) -> Any:
        self.calls.append("read")
        request, tx_id = kwargs["request"], self._new_tx_id()
        staged = self._staged[tx_id] = _FakeTransaction(self._fake_db)
        params = {
            name: _parse_value_pb(value, request.param_types[name], name)
            for name, value in request._pb.params.fields.items()
        }
        assert staged.execute_sql(request.sql, params=params) == []
        return iter([PartialResultSet(metadata=ResultSetMetadata(
            transaction=Transaction(id=tx_id), row_type=StructType(fields=[]),
        ))])


@pytest.mark.parametrize("multiplexed", [False, True], ids=["session", "multiplexed"])
@pytest.mark.parametrize("leased", [False, True], ids=["reserved", "leased"])
@pytest.mark.parametrize("ends", ["before the commit", "with the commit's answer"])
def test_the_callers_time_ends_at_the_commit(
    seeded: Any, clock: Clock, monkeypatch: pytest.MonkeyPatch, ends: str, leased: bool, multiplexed: bool
) -> None:
    """With no time left no commit is sent, and a lease's hold goes back; a
    commit answered as the time ends is the answer all the same."""
    store, database, key = seeded
    sdk = _ReadingSdkDatabase(database, monkeypatch, multiplexed=multiplexed)
    _HARNESSES.append(sdk)
    store._param_types = spanner_param_types
    monkeypatch.setattr(database, "run_in_transaction", sdk.run_in_transaction)
    door = _install_door(monkeypatch)
    client = _app(_pilot() if leased else Settings(environment="test", settle_outbox_enabled=True))
    end = clock.now + 7

    def runs_out() -> None:
        clock.now = end

    def answered_at_the_end(staged: _FakeTransaction | None) -> None:
        assert staged is not None and database._try_commit(staged)
        clock.now = end

    statements = ["batch_dml"] if leased else ["read", "batch_dml"]
    if ends == "before the commit":
        sdk.batch_hooks.append(runs_out)
        answer = _post(client, key.hash, "7500", idempotency_key=ENCLAVE_KEY)
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
        assert sdk.calls == [*statements, "rollback"]
        assert database.gateway_authorizations == {} and database.reservations == {}
        assert [path for path, _body in door.seen] == (["/v1/authorize", "/v1/refund"] if leased else [])
        return
    sdk.commit_actions.append(answered_at_the_end)
    answer = _post(client, key.hash, "7500", idempotency_key=ENCLAVE_KEY)
    assert answer.status_code == 200, answer.text
    assert sdk.calls == [*statements, "commit"]
    data = answer.json()["data"]
    assert list(database.gateway_authorizations) == [data["authorization_id"]]
    assert list(database.reservations) == [data["credit_reservation_id"]]
    assert [path for path, _body in door.seen] == (["/v1/authorize"] if leased else [])


class _Channel(grpc.Channel):
    """The network below the generated Spanner client: every Commit takes a
    time and answers as told."""

    def __init__(self, clock: Clock, answers: list[tuple[float, Exception | None]]) -> None:
        self.clock, self.answers = clock, answers
        # When each attempt began, and how long it was given.
        self.attempts: list[tuple[float, float]] = []

    def unary_unary(self, method: str, *_args: Any, **_kwargs: Any) -> Any:
        assert method.startswith("/google.spanner.v1.Spanner/")
        return SimpleNamespace(with_call=self._commit)

    def _commit(self, _request: Any, *, timeout: float, **_kwargs: Any) -> tuple[Any, Any]:
        self.attempts.append((self.clock.now, timeout))
        takes, error = self.answers.pop(0)
        self.clock.now += min(takes, timeout)
        if takes > timeout:
            raise DeadlineExceeded("the attempt's own time")
        if error is not None:
            raise error
        return CommitResponse(), None

    def unary_stream(self, *_args: Any, **_kwargs: Any) -> Any:
        return lambda *_args, **_kwargs: pytest.fail("a stream")

    stream_unary = stream_stream = unary_stream

    def subscribe(self, *_args: Any, **_kwargs: Any) -> None: ...

    def unsubscribe(self, *_args: Any, **_kwargs: Any) -> None: ...

    def close(self) -> None: ...

    def __enter__(self) -> _Channel:
        return self

    def __exit__(self, *_args: Any) -> None: ...


@pytest.mark.parametrize(
    ("answers", "oversleeps", "attempts"),
    [
        # Answered at once.
        ([(6.0, None)], 0.0, 1),
        # Tried again with less than a second left, and answered in time.
        ([(6.25, ServiceUnavailable("reset")), (0.25, None)], 0.0, 2),
        # Tried again, and cut at the caller's end.
        ([(6.25, ServiceUnavailable("reset")), (1.25, None)], 0.0, 2),
        # Not tried again once the wait for it took the rest.
        ([(6.25, ServiceUnavailable("reset"))], 1.0, 1),
    ],
)
def test_a_commit_tried_again_has_what_is_left_and_no_more(
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[float, Exception | None]],
    oversleeps: float,
    attempts: int,
) -> None:
    """The generated client itself tries a Commit again that met Unavailable,
    and gives it all of the first one's time again when under a second is
    left. Here it has what is left of the caller's."""
    last = answers[-1]
    channel = _Channel(clock, answers)
    api = SpannerClient(transport=SpannerGrpcTransport(channel=channel))
    storage_gcp_io.configure_spanner_rpc_deadlines(
        SimpleNamespace(spanner_api=api, run_in_transaction=lambda *_args, **_kwargs: None)
    )
    monkeypatch.setattr(retry_base, "time", clock)
    monkeypatch.setattr(retry_unary, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=lambda seconds: clock.sleep(seconds + oversleeps),
    ))
    end = clock.now + 7
    answered = last[1] is None and last[0] != 1.25
    with spanner_rpc_until(end), nullcontext() if answered else pytest.raises(DeadlineExceeded):
        api.commit(CommitRequest(session="a session"))
    assert len(channel.attempts) == attempts and channel.answers == []
    for began, given in channel.attempts:
        assert given > 0 and began + given == pytest.approx(end)
    assert clock.now <= end or oversleeps


@pytest.mark.parametrize(
    ("left", "waits"), [(None, 1.5), (9.0, 1.5), (1.5, 1.5), (0.25, 0.25), (0.0, None)],
)
def test_a_front_door_is_waited_for_no_longer_than_the_caller_waits(
    clock: Clock, left: float | None, waits: float | None
) -> None:
    """The list of front doors has its own time: it serves every caller, and
    one that failed for one caller's sake would serve the next ones too."""
    given: list[float] = []
    lists: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        given.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=ADMIT)

    def doors(budget: float) -> tuple[str, ...]:
        lists.append(budget)
        return ("10.0.0.1:8080",)

    client = fd.FrontDoorClient(doors, timeout_seconds=1.5, clock=lambda: 50.0, transport=httpx.MockTransport(answer))
    with spanner_rpc_until(None if left is None else clock.now + left):
        admitted = client.authorize(workspace_id="ws", request="r", estimate=1, stream=False, boot=b"b")
    assert (admitted is not None) == (waits is not None)
    assert given == ([] if waits is None else [pytest.approx(waits)])
    assert lists == ([] if waits is None else [1.5])
