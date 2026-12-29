"""An authorize works no longer than its caller waits for the answer.

A gateway waits 28 seconds for all its tries of one authorize together, and a
try may take the whole billing budget of 20. The second try after such a first
one has some seven seconds left, which it tells in ``X-TR-Time-Left-Ms``. A
hold made after them is used by no request and given back by none.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import Aborted
from starlette.requests import Request

from tests.test_gateway_authorize_spanner_operations import (
    _body,
    _seed_typed_gateway_store,
    fixed_operation_catalog,
)
from trusted_router import storage_gcp_io
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.storage_errors import transient_store_error_types
from trusted_router.storage_gcp_io import shared_rpc_budget_remaining, spanner_rpc_until

__all__ = ["fixed_operation_catalog"]


class Clock:
    """The one clock that the route and the storage read, moved by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    made = Clock()
    real = {name: getattr(time, name) for name in dir(time) if not name.startswith("_")}
    stand_in = SimpleNamespace(**{**real, "monotonic": made.monotonic, "sleep": made.sleep})
    monkeypatch.setattr(gateway, "time", stand_in)
    monkeypatch.setattr(storage_gcp_io, "time", stand_in)
    return made


def _request(*told: str) -> Request:
    headers = [(b"x-tr-time-left-ms", value.encode("latin-1")) for value in told]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


def _authorize(request: Request, body: Any) -> dict[str, Any]:
    return asyncio.run(gateway.authorize_gateway(request, body, Settings(environment="test")))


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
        (("999999",), 20.0),
        # What is no number of milliseconds, or not one, says nothing.
        (("",), 20.0),
        (("-1",), 20.0),
        (("+7500",), 20.0),
        (("7.5",), 20.0),
        (("7500ms",), 20.0),
        (("1e3",), 20.0),
        (("\xb2",), 20.0),
        (("1000000",), 20.0),
        (("7500", "7500"), 20.0),
    ],
)
def test_the_work_ends_before_the_caller_stops_waiting(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, told: tuple[str, ...], budget: float
) -> None:
    seen: list[float | None] = []

    def work(*_args: Any) -> dict[str, Any]:
        seen.append(shared_rpc_budget_remaining())
        return {"data": {}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync_impl", work)

    async def twice() -> None:
        settings = Settings(environment="test")
        await gateway.authorize_gateway(_request(*told), _body("key"), settings)
        # The next request of the same task has its own time.
        assert shared_rpc_budget_remaining() is None
        await gateway.authorize_gateway(_request(), _body("key"), settings)

    asyncio.run(twice())
    assert seen == [pytest.approx(budget, abs=1e-6), pytest.approx(20.0, abs=1e-6)]


def test_an_earlier_deadline_stands(clock: Clock) -> None:
    with spanner_rpc_until(clock.now + 5):
        with spanner_rpc_until(clock.now + 9):
            assert shared_rpc_budget_remaining() == pytest.approx(5)
        with spanner_rpc_until(None):
            assert shared_rpc_budget_remaining() == pytest.approx(5)
        with spanner_rpc_until(clock.now + 3):
            assert shared_rpc_budget_remaining() == pytest.approx(3)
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
    if made:
        answer = _authorize(_request(*told), _body(key.hash))  # type: ignore[attr-defined]
        assert list(database.reservations) == [answer["data"]["credit_reservation_id"]]  # type: ignore[attr-defined]
        return
    # The app answers each of these with a 503 that may be tried again.
    with pytest.raises(transient_store_error_types()):
        _authorize(_request(*told), _body(key.hash))  # type: ignore[attr-defined]
    assert database.reservations == {}  # type: ignore[attr-defined]
    # The key's place in the admission is free again: the next try goes through.
    answer = _authorize(_request("28000"), _body(key.hash))  # type: ignore[attr-defined]
    assert list(database.reservations) == [answer["data"]["credit_reservation_id"]]  # type: ignore[attr-defined]
