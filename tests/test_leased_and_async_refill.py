"""Auto-refill after a settle the fast path or the async wire took.

Today's settle checks its workspace's auto-refill after every customer credit
settle (routes/internal/gateway._schedule_auto_refill): on the internal
surface its intent carries the check to the payment-owning drain, and on the
others the check runs in this process. A leased settle answered before that
check and an async settle never made it, so neither ever refilled. Each now
makes it (auto_refill.check_after_fast_settle), after a settle that charged or
may yet charge and never after one that ended uncharged, against a balance
that counts what open leases hold as unspent and an answered settle as booked
(typed_balance.refill_available)."""

from __future__ import annotations

import copy
import datetime as dt
import json
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_async_settle_handler as async_tests
from tests import test_settle_outbox_drain as drain_tests
from tests.test_async_settle_handler import _drain_async, call, prepare
from tests.test_fastpath_frontdoor import _Door
from tests.test_fastpath_lease_headroom_503 import _seed_leases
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
from tests.test_settle_outbox_drain import fake_store as fake_store  # noqa: F401 - the fixture
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import auto_refill
from trusted_router.services import auto_refill_outbox_drain as refill_drain
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_models import CreditAccount, GatewayAuthorization, SettleOutboxRow
from trusted_router.typed_balance import UnbookedSettle, refill_available

env = async_tests.env

Check = tuple[str, str | None, UnbookedSettle | None]


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[Check]:
    """Each refill check that reached the threshold test: its workspace, its
    idempotency key and the unbooked settle it counted; nothing is charged."""
    seen: list[Check] = []

    def check(
        workspace_id: str, *, settings: Any, idempotency_key: str | None = None,
        unbooked: UnbookedSettle | None = None,
    ) -> auto_refill.AutoRefillOutcome:
        seen.append((workspace_id, idempotency_key, unbooked))
        return auto_refill.AutoRefillOutcome(fired=False, reason="above_threshold")

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", check)
    monkeypatch.setattr(auto_refill, "_disabled_until", {})
    monkeypatch.setattr(auto_refill, "_checking", set())
    return seen


def _combined() -> Any:
    return _pilot(service_surface="combined")


def _key(authorization_id: str) -> str:
    return auto_refill.settlement_auto_refill_idempotency_key(authorization_id)


def _leased(door: _Door, *, success: bool = True) -> tuple[Any, Any, dict[str, Any]]:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    gateway._settle_gateway_authorization(_settle_body(authorized, success=success), success=success, settings=_combined())
    return store, database, authorized


# The leased settle (gateway._settle_leased_authorization).


def test_a_leased_settle_the_lease_charged_checks_the_refill(door: _Door, checks: list[Check]) -> None:
    store, database, authorized = _leased(door)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.finalization_outcome == "settled"
    # No projection: the lease books the charge itself.
    assert checks == [(WORKSPACE, _key(authorization.id), None)]
    (intent,) = _pending_intents(database, authorization.id)
    assert intent["auto_refill_workspace_id"] is None


def test_a_leased_settle_the_lease_has_not_decided_checks_the_refill(door: _Door, checks: list[Check]) -> None:
    door.answers["/v1/settle"] = {"Status": "recorded"}
    _store, _database, authorized = _leased(door)
    assert checks == [(WORKSPACE, _key(authorized["authorization_id"]), None)]


@pytest.mark.parametrize("answer", [
    {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True},
    {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
    # Another kind won at the owner, before any record says so.
    {"Status": "won", "Kind": "refund", "Charge": 0},
])
def test_a_leased_settle_the_lease_ended_uncharged_checks_nothing(
    door: _Door, checks: list[Check], answer: dict[str, Any],
) -> None:
    door.answers["/v1/settle"] = answer
    _leased(door)
    assert checks == []


@pytest.mark.parametrize(("answer", "checked"), [
    ({"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}, False),
    ({"Status": "won", "Kind": "settle", "Charge": 306}, True),
])
def test_a_decided_settle_whose_records_fail_checks_as_decided(
    door: _Door, checks: list[Check], monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], checked: bool,
) -> None:
    store, _database, key = _seed()

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("records unavailable")

    monkeypatch.setattr(store, "typed_finalize_leased_result", fail)
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    door.answers["/v1/settle"] = answer
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_combined())["data"]
    assert data["disposition"] == "intent_durable"
    assert checks == ([(WORKSPACE, _key(authorized["authorization_id"]), None)] if checked else [])


@pytest.mark.parametrize("answer", [None, {"Status": "recorded"}])
def test_a_leased_refund_checks_nothing(door: _Door, checks: list[Check], answer: dict[str, Any] | None) -> None:
    if answer is not None:
        door.answers["/v1/refund"] = answer
    _leased(door, success=False)
    assert checks == []


def test_a_leased_byok_settle_checks_nothing(door: _Door, checks: list[Check]) -> None:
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
    door: _Door, checks: list[Check],
) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert checks == []
    (intent,) = _pending_intents(database, authorization.id)
    assert intent["auto_refill_workspace_id"] == WORKSPACE and intent["auto_refill_status"] == "pending"


def test_a_resolved_frozen_winner_makes_its_refill(checks: list[Check]) -> None:
    """A legacy settle that finished an async intent makes the check that
    intent's own answer would have (combined) or repairs its attachment
    (internal)."""
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    winner = store.get_gateway_authorization(authorized["authorization_id"])
    assert winner is not None
    attached: list[tuple[str, str, int]] = []
    outbox = SimpleNamespace(attach_auto_refill=lambda aid, ws, *, initial_delay_seconds: attached.append(
        (aid, ws, initial_delay_seconds)) or True)
    gateway._refill_after_frozen_winner(
        winner, settings=_combined(), background_tasks=None, credit_settle=True, refill_required=False, outbox=outbox,
    )
    assert checks == [(WORKSPACE, _key(winner.id), None)] and attached == []
    gateway._refill_after_frozen_winner(
        winner, settings=_pilot(), background_tasks=None, credit_settle=True, refill_required=True, outbox=outbox,
    )
    assert len(checks) == 1 and attached == [(winner.id, WORKSPACE, 60)]


# The async wire (services/async_settle_handler).


def _background(result: Any) -> tuple[Any, tuple[Any, ...], dict[str, Any]] | None:
    task = result.background
    return None if task is None else (task.func, task.args, task.kwargs)


def _run(result: Any) -> None:
    func, args, kwargs = _background(result) or (None, (), {})
    assert func is not None
    func(*args, **kwargs)


def test_an_accepted_async_settle_counts_its_booking_until_it_is_booked(env: Any, checks: list[Check]) -> None:
    body, auth, _key_row = prepare(env)
    row = async_tests.row_for(env, body)
    result = call(env, body)
    assert result.status_code == 202
    assert _background(result) == (
        auto_refill.check_after_fast_settle,
        (auth.id, "ws-v1"),
        {"settings": env[3], "reservation_id": row.reservation_id, "charge": 2},
    )
    # The row asks the drain for nothing: the check runs here.
    assert env[1].settle_outbox[(auth.id, "settle")]["auto_refill_workspace_id"] is None
    _run(result)
    assert checks == [("ws-v1", _key(auth.id), UnbookedSettle(str(row.reservation_id), 2))]
    # Booked, a retry's check reads the booked balance, under the one key.
    _drain_async()
    again = call(env, body)
    assert json.loads(again.body)["data"]["acceptance"]["status"] == "duplicate"
    _run(again)
    assert checks[1] == ("ws-v1", _key(auth.id), None)


def test_an_accepted_settle_a_refund_beat_checks_nothing(env: Any, checks: list[Check]) -> None:
    """Whatever the settle's answer said, the check reads the authorization
    when it runs."""
    body, auth, _key_row = prepare(env)
    result = call(env, body)
    refund = copy.deepcopy(body)
    refund["terminal"].update(terminal_kind="refund", charge_micro=0)
    assert call(env, refund, synchronous=True).status_code == 200
    refunded = env[0].get_gateway_authorization(auth.id)
    assert refunded is not None and auto_refill.settled_without_charge(refunded)
    _run(result)
    assert checks == []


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


def _internal(cfg: Any) -> Any:
    return cfg.model_copy(update={"service_surface": "internal"})


def _parse(value: Any) -> dt.datetime:
    return value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def test_an_async_settle_on_the_internal_surface_leaves_the_check_to_the_drain(env: Any) -> None:
    store, db, rt, cfg = env
    body, auth, _key_row = prepare(env)
    result = handler.handle(
        json.dumps(body).encode(), kind="settle", runtime=rt, settings=_internal(cfg), started=handler.time.monotonic(),
    )
    assert result.status_code == 202 and result.background is None
    row = db.settle_outbox[(auth.id, "settle")]
    assert row["auto_refill_workspace_id"] == "ws-v1" and row["auto_refill_status"] == "pending"
    # Due after the settle, as the gateway's attached intents are.
    waited = _parse(row["auto_refill_next_attempt_at"]) - _parse(row["created_at"])
    assert dt.timedelta(seconds=59) <= waited <= dt.timedelta(seconds=61)


def test_a_synchronous_settle_on_the_internal_surface_records_its_refill(env: Any) -> None:
    store, db, rt, cfg = env
    body, auth, _key_row = prepare(env)
    result = handler.handle(
        json.dumps(body).encode(), kind="settle", runtime=rt, settings=_internal(cfg),
        started=handler.time.monotonic(), synchronous=True,
    )
    assert result.status_code == 200
    row = db.settle_outbox[(auth.id, "settle")]
    assert row["status"] == "done"
    assert row["auto_refill_workspace_id"] == "ws-v1" and row["auto_refill_status"] == "pending"


def test_a_synchronous_settle_elsewhere_records_no_intent(env: Any, checks: list[Check]) -> None:
    store, db, rt, cfg = env
    body, auth, _key_row = prepare(env)
    result = call(env, body, synchronous=True)
    assert result.status_code == 200 and (auth.id, "settle") not in db.settle_outbox
    _run(result)
    assert checks == [("ws-v1", _key(auth.id), None)]


def test_an_async_refund_on_the_internal_surface_asks_the_drain_for_nothing(env: Any) -> None:
    store, db, rt, cfg = env
    body, auth, _key_row = prepare(env, kind="refund")
    handler.handle(
        json.dumps(body).encode(), kind="refund", runtime=rt, settings=_internal(cfg), started=handler.time.monotonic(),
    )
    assert db.settle_outbox[(auth.id, "refund")]["auto_refill_workspace_id"] is None


# The balance the threshold is compared with (typed_balance.refill_available).


def _balance(database: Any, *, credits: int, reserved: int, usage: int = 0) -> None:
    database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)].update(
        total_credits=credits, total_usage=usage, reserved=reserved,
    )


def test_what_live_leases_hold_counts_as_unspent() -> None:
    store, database, _key_row = _seed()
    _balance(database, credits=50_000_000, reserved=48_000_000, usage=1_000_000)
    _seed_leases(database, WORKSPACE, (
        ("open", ((0, 30_000_000, 2_000_000),)),
        ("draining", ((0, 20_000_000, 0),)),
        ("closed", ((0, 9_000_000, 0),)),
    ))
    # 50 - 1 - 48 + (28 + 20): the closed lease holds nothing.
    assert refill_available(WORKSPACE, store=store) == 49_000_000


def test_an_open_reservation_counts_as_booked_and_a_settled_one_as_it_is() -> None:
    store, database, _key_row = _seed()
    _balance(database, credits=15_000_000, reserved=6_000_000)
    database.reservations["res-refill"] = {"reservation_id": "res-refill", "settled": False, "credit_reserved_micro": 6_000_000}
    assert refill_available(WORKSPACE, store=store) == 9_000_000
    # The estimate is released and the charge spent: 15 - 0.01.
    assert refill_available(WORKSPACE, store=store, unbooked=UnbookedSettle("res-refill", 10_000)) == 14_990_000
    # An overrun spends past its hold.
    assert refill_available(WORKSPACE, store=store, unbooked=UnbookedSettle("res-refill", 7_000_000)) == 8_000_000
    database.reservations["res-refill"]["settled"] = True
    assert refill_available(WORKSPACE, store=store, unbooked=UnbookedSettle("res-refill", 10_000)) == 9_000_000
    assert refill_available(WORKSPACE, store=store, unbooked=UnbookedSettle("res-absent", 10_000)) == 9_000_000


def _enabled(store: Any) -> None:
    store._write_entity("credit", WORKSPACE, CreditAccount(
        workspace_id=WORKSPACE, auto_refill_enabled=True,
        auto_refill_threshold_microdollars=10_000_000, auto_refill_amount_microdollars=20_000_000,
    ))


def _reason(**kwargs: Any) -> str:
    return auto_refill.maybe_charge_after_settle(WORKSPACE, settings=_combined(), **kwargs).reason


def test_a_workspace_whose_leases_hold_its_balance_is_not_below_its_level() -> None:
    """Below the level the check goes on to the payment method, which this
    workspace has none of; above it, it stops."""
    store, database, _key_row = _seed()
    _enabled(store)
    _balance(database, credits=50_000_000, reserved=48_000_000)
    assert _reason() == "no_payment_method"
    _seed_leases(database, WORKSPACE, (("open", ((0, 48_000_000, 0),)),))
    assert _reason() == "above_threshold"


def test_an_unbooked_settle_neither_charges_early_nor_misses_its_overrun() -> None:
    store, database, _key_row = _seed()
    _enabled(store)
    _balance(database, credits=15_000_000, reserved=6_000_000)
    database.reservations["res-refill"] = {"reservation_id": "res-refill", "settled": False, "credit_reserved_micro": 6_000_000}
    assert _reason() == "no_payment_method"
    assert _reason(unbooked=UnbookedSettle("res-refill", 10_000)) == "above_threshold"
    database.reservations["res-refill"]["credit_reserved_micro"] = 1_000_000
    _balance(database, credits=15_000_000, reserved=1_000_000)
    assert _reason() == "above_threshold"
    assert _reason(unbooked=UnbookedSettle("res-refill", 7_000_000)) == "no_payment_method"


# check_after_fast_settle's own limits.


def test_a_workspace_found_without_auto_refill_is_not_read_again_for_a_while(
    monkeypatch: pytest.MonkeyPatch, checks: list[Check],
) -> None:
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    answers = iter(["disabled", "above_threshold"])

    def check(workspace_id: str, **kwargs: Any) -> auto_refill.AutoRefillOutcome:
        checks.append((workspace_id, kwargs.get("idempotency_key"), kwargs.get("unbooked")))
        return auto_refill.AutoRefillOutcome(fired=False, reason=next(answers))

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", check)
    clock = [1_000.0]
    monkeypatch.setattr(auto_refill.time, "monotonic", lambda: clock[0])
    aid = authorized["authorization_id"]
    auto_refill.check_after_fast_settle(aid, WORKSPACE, settings=_combined())
    auto_refill.check_after_fast_settle(aid, WORKSPACE, settings=_combined())
    assert len(checks) == 1
    clock[0] += auto_refill.DISABLED_RECHECK_SECONDS + 1
    auto_refill.check_after_fast_settle(aid, WORKSPACE, settings=_combined())
    assert len(checks) == 2


def test_a_check_already_running_for_the_workspace_is_not_doubled(checks: list[Check]) -> None:
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    auto_refill._checking.add(WORKSPACE)
    assert auto_refill.check_after_fast_settle(authorized["authorization_id"], WORKSPACE, settings=_combined()) is None
    assert checks == []


def test_a_failed_check_is_logged_and_the_next_one_runs(monkeypatch: pytest.MonkeyPatch, checks: list[Check]) -> None:
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]

    def fail(_workspace_id: str, **_kwargs: Any) -> auto_refill.AutoRefillOutcome:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", fail)
    assert auto_refill.check_after_fast_settle(authorized["authorization_id"], WORKSPACE, settings=_combined()) is None
    assert WORKSPACE not in auto_refill._checking


# The payment-owning drain (services/auto_refill_outbox_drain).


@pytest.mark.parametrize(("ending", "resolution"), [
    ({"settled": True, "finalization_outcome": "refunded", "finalized_cost_microdollars": 0}, "settlement_uncharged"),
    ({"settled": True, "finalization_outcome": "reaped_snapshot", "finalized_cost_microdollars": 0},
     "settlement_uncharged"),
    (None, "authorization_missing"),
])
def test_the_drain_charges_nothing_for_a_settle_that_charged_nothing(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, ending: dict[str, Any] | None, resolution: str,
) -> None:
    store, db = fake_store
    ws = "ws-refill-uncharged"
    drain_tests._seed_credit(store, ws)
    key = drain_tests._make_key(store, ws)
    auth = drain_tests._typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = drain_tests._row(auth)
    row.auto_refill_workspace_id = ws
    outbox = drain_tests._outbox(store)
    assert outbox.enqueue(row) == "inserted"
    db.settle_outbox[(auth.id, "settle")]["auto_refill_next_attempt_at"] = drain_tests.EXPIRED_AT
    ended = None if ending is None else GatewayAuthorization(**{**auth.__dict__, **ending})
    monkeypatch.setattr(type(store), "get_gateway_authorization", lambda _self, _aid: ended)
    calls: list[str] = []
    monkeypatch.setattr(
        refill_drain, "maybe_charge_after_settle",
        lambda workspace_id, **_kwargs: calls.append(workspace_id) or auto_refill.AutoRefillOutcome(True, "charged"),
    )
    drained = refill_drain.drain_auto_refill_outbox(Settings(environment="test", service_surface="control"), limit=10)
    assert calls == []
    assert drained["outcomes"] == {resolution: 1}
    queued = outbox.get_auto_refill(auth.id)
    assert queued is not None and queued.status == "done"


def test_the_drain_charges_after_a_settle_that_charged(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The positive control: the same row, settled with a charge, is checked."""
    store, db = fake_store
    ws = "ws-refill-charged"
    drain_tests._seed_credit(store, ws)
    key = drain_tests._make_key(store, ws)
    auth = drain_tests._typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = drain_tests._row(auth)
    row.auto_refill_workspace_id = ws
    outbox = drain_tests._outbox(store)
    assert outbox.enqueue(row) == "inserted"
    db.settle_outbox[(auth.id, "settle")]["auto_refill_next_attempt_at"] = drain_tests.EXPIRED_AT
    charged = GatewayAuthorization(**{
        **auth.__dict__, "settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 306,
    })
    monkeypatch.setattr(type(store), "get_gateway_authorization", lambda _self, _aid: charged)
    calls: list[str] = []
    monkeypatch.setattr(
        refill_drain, "maybe_charge_after_settle",
        lambda workspace_id, **_kwargs: calls.append(workspace_id) or auto_refill.AutoRefillOutcome(
            fired=False, reason="above_threshold"),
    )
    refill_drain.drain_auto_refill_outbox(Settings(environment="test", service_surface="control"), limit=10)
    assert calls == [ws]
