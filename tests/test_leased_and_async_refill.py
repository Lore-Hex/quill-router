"""Auto-refill after a settle the fast path or the async wire took.

Today's settle checks its workspace's auto-refill after every customer credit
settle (routes/internal/gateway._schedule_auto_refill): on the internal
surface its intent carries the check to the payment-owning drain, and on the
others the check runs in this process. A leased settle answered before that
check and an async settle never made it, so neither ever refilled. Each now
makes it on its surface, after a settle that charges or may yet charge."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests import test_async_settle_handler as async_tests
from tests.test_async_settle_handler import call, prepare
from tests.test_fastpath_frontdoor import _Door
from tests.test_fastpath_pilot_route import (
    MODEL,
    WORKSPACE,
    _body,
    _pending_intents,
    _pilot,
    _request,
    _seed,
    _settle_body,
)
from tests.test_fastpath_pilot_route import door as door  # noqa: F401 - the fixture
from trusted_router.routes.internal import gateway
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import auto_refill
from trusted_router.storage_models import SettleOutboxRow

env = async_tests.env


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Each in-process refill check, its workspace and its idempotency key;
    nothing is charged."""
    seen: list[tuple[str, str | None]] = []

    def check(workspace_id: str, *, settings: Any, idempotency_key: str | None = None) -> auto_refill.AutoRefillOutcome:
        seen.append((workspace_id, idempotency_key))
        return auto_refill.AutoRefillOutcome(fired=False, reason="above_threshold")

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", check)
    return seen


def _combined() -> Any:
    return _pilot(service_surface="combined")


def _key(authorization_id: str) -> str:
    return auto_refill.settlement_auto_refill_idempotency_key(authorization_id)


def test_a_leased_settle_the_lease_charged_checks_the_refill(door: _Door, checks: list[Any]) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_combined())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "settled"
    assert checks == [(WORKSPACE, _key(authorization.id))]
    # This surface's intent asks the drain for nothing: the check ran here.
    (intent,) = _pending_intents(database, authorization.id)
    assert intent["auto_refill_workspace_id"] is None


def test_a_leased_settle_the_lease_has_not_decided_checks_the_refill(door: _Door, checks: list[Any]) -> None:
    """The intent is pending with the charge, which the drain books unless
    the lease decides otherwise; today's settle left to the drain checks too."""
    _store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_combined())["data"]
    assert data["disposition"] == "intent_durable"
    assert checks == [(WORKSPACE, _key(authorized["authorization_id"]))]


@pytest.mark.parametrize("outcome", ["refunded", "released"])
def test_a_leased_settle_the_lease_ended_uncharged_checks_nothing(
    door: _Door, checks: list[Any], outcome: str,
) -> None:
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    door.answers["/v1/settle"] = {"Status": "settled", "Outcome": outcome, "Cost": 0, "CostKnown": True}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_combined())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "refunded"
    assert checks == []


@pytest.mark.parametrize("answer", [None, {"Status": "recorded"}])
def test_a_leased_refund_checks_nothing(door: _Door, checks: list[Any], answer: dict[str, Any] | None) -> None:
    """Decided, or left to the drain."""
    _store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    if answer is not None:
        door.answers["/v1/refund"] = answer
    gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=_combined())
    assert checks == []


def test_a_leased_byok_settle_checks_nothing(door: _Door, checks: list[Any]) -> None:
    """Today's check follows credit settles only: a key's own provider paid."""
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    intent = SettleOutboxRow(
        authorization_id=authorization.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type="BYOK",
    )
    gateway._settle_leased_authorization(
        authorization, settings=_combined(), success=True, actual_cost=306, selected_usage_type="BYOK",
        generation=None, refund_benchmark=None, settle_intent=intent, typed_store=gateway.typed_billing_store(store),
        background_tasks=None, customer_billing_event=True, generation_model_id=MODEL, generation_provider="anthropic",
    )
    assert checks == []


def test_a_leased_settle_on_the_internal_surface_leaves_the_check_to_the_drain(
    door: _Door, checks: list[Any],
) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert checks == []
    (intent,) = _pending_intents(database, authorization.id)
    assert intent["auto_refill_workspace_id"] == WORKSPACE and intent["auto_refill_status"] == "pending"


def _background(result: Any) -> tuple[Any, tuple[Any, ...], dict[str, Any]] | None:
    task = result.background
    return None if task is None else (task.func, task.args, task.kwargs)


def test_an_accepted_async_settle_checks_the_refill_after_its_answer(env: Any) -> None:
    body, auth, _key_row = prepare(env)
    result = call(env, body)
    assert result.status_code == 202
    assert _background(result) == (
        auto_refill.maybe_charge_after_settle,
        ("ws-v1",),
        {"settings": env[3], "idempotency_key": _key(auth.id)},
    )
    # The row asks the drain for nothing: the check runs here.
    assert env[1].settle_outbox[(auth.id, "settle")]["auto_refill_workspace_id"] is None
    # A retry answers the same, and its check shares the one key.
    again = call(env, body)
    assert json.loads(again.body)["data"]["acceptance"]["status"] == "duplicate"
    background = _background(again)
    assert background is not None and background[2]["idempotency_key"] == _key(auth.id)


def test_an_async_refund_checks_nothing(env: Any) -> None:
    body, _auth, _key_row = prepare(env, kind="refund")
    result = call(env, body)
    assert result.status_code == 202 and result.background is None


def test_a_settle_answered_as_refunded_or_failed_checks_nothing(env: Any) -> None:
    body, _auth, _key_row = prepare(env)
    row = async_tests.row_for(env, body)
    for status in ("refunded", "failed"):
        answer = handler.SettlementResponse({}, status_code=200, row=row, status=status)
        handler.schedule_refill(answer, env[3])
        assert answer.background is None
    settled = handler.SettlementResponse({}, status_code=200, row=row, status="settled")
    handler.schedule_refill(settled, env[3])
    assert settled.background is not None


def test_an_async_settle_on_the_internal_surface_leaves_the_check_to_the_drain(env: Any) -> None:
    store, db, rt, cfg = env
    internal = cfg.model_copy(update={"service_surface": "internal"})
    body, auth, _key_row = prepare(env)
    result = handler.handle(
        json.dumps(body).encode(), kind="settle", runtime=rt, settings=internal, started=handler.time.monotonic(),
    )
    assert result.status_code == 202 and result.background is None
    row = db.settle_outbox[(auth.id, "settle")]
    assert row["auto_refill_workspace_id"] == "ws-v1" and row["auto_refill_status"] == "pending"


def test_an_async_refund_on_the_internal_surface_asks_the_drain_for_nothing(env: Any) -> None:
    store, db, rt, cfg = env
    internal = cfg.model_copy(update={"service_surface": "internal"})
    body, auth, _key_row = prepare(env, kind="refund")
    handler.handle(
        json.dumps(body).encode(), kind="refund", runtime=rt, settings=internal, started=handler.time.monotonic(),
    )
    assert db.settle_outbox[(auth.id, "refund")]["auto_refill_workspace_id"] is None
