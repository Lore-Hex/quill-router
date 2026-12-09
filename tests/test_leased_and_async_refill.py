"""Auto-refill after a settle the fast path or the async wire took.

Today's settle checks its workspace's auto-refill after every customer credit
settle (routes/internal/gateway._schedule_auto_refill): on the internal
surface its intent carries the check to the payment-owning drain, and on the
others the check runs in this process after the settle's own booking. A
leased settle (booked by its lease) and an async settle (booked by the settle
drain) never made it, so neither ever refilled.

Each now attaches the check to the intent it writes, for a workspace with
auto-refill on (auto_refill.refill_wanted), and the refill drain makes it a
minute later, once the settle is booked, and none after an uncharged end. A
synchronous async-wire settle writes no intent: on the combined surface it
makes today's synchronous check once its booking is done. The threshold is
compared with a balance that counts what open leases hold as unspent
(typed_balance.refill_available), and the claim that decides the charge uses
the same balance."""

from __future__ import annotations

import copy
import datetime as dt
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_async_settle_handler as async_tests
from tests import test_settle_outbox_drain as drain_tests
from tests.test_async_settle_handler import call, prepare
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
from trusted_router.services import async_settle_memory as memory
from trusted_router.services import auto_refill
from trusted_router.services import auto_refill_outbox_drain as refill_drain
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_models import CreditAccount, GatewayAuthorization, SettleOutboxRow
from trusted_router.typed_balance import refill_available
from trusted_router.types import UsageType

env = async_tests.env


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Each refill check that reached the threshold test, with its idempotency
    key; nothing is charged."""
    seen: list[tuple[str, str | None]] = []

    def check(workspace_id: str, *, settings: Any, idempotency_key: str | None = None) -> auto_refill.AutoRefillOutcome:
        seen.append((workspace_id, idempotency_key))
        return auto_refill.AutoRefillOutcome(fired=False, reason="above_threshold")

    monkeypatch.setattr(auto_refill, "maybe_charge_after_settle", check)
    return seen


@pytest.fixture
def wanted(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """auto_refill.refill_wanted, answering ``answer`` and recording each
    workspace asked."""
    state = SimpleNamespace(answer=True, asked=[])

    def ask(workspace_id: str) -> bool:
        state.asked.append(workspace_id)
        return bool(state.answer)

    monkeypatch.setattr(auto_refill, "refill_wanted", ask)
    return state


def _combined() -> Any:
    return _pilot(service_surface="combined")


def _key(authorization_id: str) -> str:
    return auto_refill.settlement_auto_refill_idempotency_key(authorization_id)


def _parse(value: Any) -> dt.datetime:
    return value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _waits_a_minute(row: dict[str, Any]) -> bool:
    waited = _parse(row["auto_refill_next_attempt_at"]) - _parse(row["created_at"])
    return dt.timedelta(seconds=59) <= waited <= dt.timedelta(seconds=61)


def _leased(door: _Door, settings: Any, *, success: bool = True) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)["data"]
    data = gateway._settle_gateway_authorization(
        _settle_body(authorized, success=success), success=success, settings=settings,
    )["data"]
    (intent,) = _pending_intents(database, authorized["authorization_id"])
    return store, intent, data


# The leased settle (gateway._settle_leased_authorization).


def test_a_leased_settle_attaches_its_check_to_its_intent(
    door: _Door, wanted: SimpleNamespace, checks: list[tuple[str, str | None]],
) -> None:
    store, intent, _data = _leased(door, _combined())
    authorization = store.get_gateway_authorization(intent["authorization_id"])
    assert authorization is not None and authorization.finalization_outcome == "settled"
    assert wanted.asked == [WORKSPACE]
    # Resolved with the records, the intent keeps its refill for the drain,
    # due a minute later, once the lease has booked the charge.
    assert intent["status"] == "done"
    assert intent["auto_refill_workspace_id"] == WORKSPACE and intent["auto_refill_status"] == "pending"
    assert _waits_a_minute(intent)
    # No check runs here.
    assert checks == []


def test_a_leased_settle_of_a_workspace_without_auto_refill_attaches_nothing(
    door: _Door, wanted: SimpleNamespace,
) -> None:
    wanted.answer = False
    _store, intent, _data = _leased(door, _combined())
    assert wanted.asked == [WORKSPACE]
    assert intent["auto_refill_workspace_id"] is None and intent["auto_refill_status"] is None


@pytest.mark.parametrize("answer", [
    {"Status": "recorded"},
    {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True},
    {"Status": "won", "Kind": "refund", "Charge": 0},
])
def test_an_undecided_or_uncharged_leased_settle_leaves_the_check_to_the_drain(
    door: _Door, wanted: SimpleNamespace, checks: list[tuple[str, str | None]], answer: dict[str, Any],
) -> None:
    """The intent is written before the front door answers; the drain checks
    once the authorization settles, and not at all if it ends uncharged."""
    door.answers["/v1/settle"] = answer
    _store, intent, _data = _leased(door, _combined())
    assert intent["auto_refill_workspace_id"] == WORKSPACE
    assert checks == []


def test_a_settle_whose_records_fail_keeps_its_attachment(
    door: _Door, wanted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = _seed()

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("records unavailable")

    monkeypatch.setattr(store, "typed_finalize_leased_result", fail)
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_combined())["data"]
    assert data["disposition"] == "intent_durable"
    (intent,) = _pending_intents(database, authorized["authorization_id"])
    assert intent["status"] == "pending" and intent["auto_refill_workspace_id"] == WORKSPACE


@pytest.mark.parametrize("answer", [None, {"Status": "recorded"}])
def test_a_leased_refund_attaches_nothing(door: _Door, wanted: SimpleNamespace, answer: dict[str, Any] | None) -> None:
    if answer is not None:
        door.answers["/v1/refund"] = answer
    _store, intent, _data = _leased(door, _combined(), success=False)
    assert wanted.asked == []
    assert intent["auto_refill_workspace_id"] is None


def test_a_leased_byok_settle_attaches_nothing(door: _Door, wanted: SimpleNamespace) -> None:
    """Today's check follows credit settles only: a key's own provider paid."""
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _combined())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    intent = SettleOutboxRow(
        authorization_id=authorization.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type="BYOK", reservation_id=authorization.credit_reservation_id,
    )
    gateway._settle_leased_authorization(
        authorization, settings=_combined(), success=True, actual_cost=306, selected_usage_type="BYOK",
        generation=None, refund_benchmark=None, settle_intent=intent, typed_store=gateway.typed_billing_store(store),
        background_tasks=None, customer_billing_event=True, generation_model_id=MODEL, generation_provider="anthropic",
    )
    assert wanted.asked == []
    (written,) = _pending_intents(database, authorization.id)
    assert written["auto_refill_workspace_id"] is None


def test_a_leased_settle_on_the_internal_surface_attaches_as_today(door: _Door, wanted: SimpleNamespace) -> None:
    """Every credit settle's intent carries the check there, read setting or
    not (gateway refill_required)."""
    store, intent, _data = _leased(door, _pilot())
    assert wanted.asked == []
    assert intent["auto_refill_workspace_id"] == WORKSPACE and intent["auto_refill_status"] == "pending"


# The async wire (services/async_settle_handler, async_settle_memory).


def _internal(cfg: Any) -> Any:
    return cfg.model_copy(update={"service_surface": "internal"})


def _handle(env: Any, body: dict[str, Any], settings: Any, **kwargs: Any) -> Any:
    _store, _db, rt, _cfg = env
    return handler.handle(
        handler.json.dumps(body).encode(), kind=body["terminal"]["terminal_kind"], runtime=rt, settings=settings,
        started=handler.time.monotonic(), **kwargs,
    )


def test_an_accepted_settle_attaches_its_check_to_its_intent(env: Any, wanted: SimpleNamespace) -> None:
    body, auth, _key_row = prepare(env)
    result = call(env, body)
    assert result.status_code == 202 and result.background is None
    assert wanted.asked == ["ws-v1"]
    row = env[1].settle_outbox[(auth.id, "settle")]
    assert row["auto_refill_workspace_id"] == "ws-v1" and row["auto_refill_status"] == "pending"
    # Due after the settle drain books it, as the gateway's attached intents are.
    assert _waits_a_minute(row)


def test_an_accepted_settle_of_a_workspace_without_auto_refill_attaches_nothing(
    env: Any, wanted: SimpleNamespace,
) -> None:
    wanted.answer = False
    body, auth, _key_row = prepare(env)
    assert call(env, body).status_code == 202
    assert env[1].settle_outbox[(auth.id, "settle")]["auto_refill_workspace_id"] is None


def test_an_async_refund_attaches_nothing(env: Any, wanted: SimpleNamespace) -> None:
    body, auth, _key_row = prepare(env, kind="refund")
    result = call(env, body)
    assert result.status_code == 202 and result.background is None
    assert wanted.asked == []
    assert env[1].settle_outbox[(auth.id, "refund")]["auto_refill_workspace_id"] is None


def test_an_accepted_settle_on_the_internal_surface_attaches_as_today(env: Any, wanted: SimpleNamespace) -> None:
    body, auth, _key_row = prepare(env)
    result = _handle(env, body, _internal(env[3]))
    assert result.status_code == 202 and result.background is None
    assert wanted.asked == []
    row = env[1].settle_outbox[(auth.id, "settle")]
    assert row["auto_refill_workspace_id"] == "ws-v1" and _waits_a_minute(row)


@pytest.mark.parametrize(("internal", "answer", "attached"), [
    (False, True, True), (False, False, False), (True, False, True),
])
def test_the_memory_writer_attaches_the_check_when_it_writes(
    env: Any, wanted: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, internal: bool, answer: bool, attached: bool,
) -> None:
    """Memory mode answers before any write; the writer reads the setting off
    the answer's clock."""
    wanted.answer = answer
    body, _auth, _key_row = prepare(env)
    written: list[SettleOutboxRow] = []
    monkeypatch.setattr(handler, "enqueue", lambda _outbox, row, _deadline: written.append(row))
    writer = memory.MemoryHandoff(outbox=lambda: SimpleNamespace(), internal=internal)
    # The test is the writer: write_once runs here, not on the thread.
    monkeypatch.setattr(writer.thread, "is_alive", lambda: True)
    queued = async_tests.row_for(env, body)
    writer.accept(queued)
    assert writer.index[(queued.authorization_id, "settle")].row.auto_refill_workspace_id is None
    assert writer.write_once()
    (row,) = written
    assert row.auto_refill_workspace_id == ("ws-v1" if attached else None)
    assert wanted.asked == ([] if internal else ["ws-v1"])


def test_a_synchronous_settle_on_the_combined_surface_checks_after_its_booking(
    env: Any, checks: list[tuple[str, str | None]], wanted: SimpleNamespace,
) -> None:
    store, db, _rt, cfg = env
    body, auth, _key_row = prepare(env)
    result = call(env, body, synchronous=True)
    assert result.status_code == 200 and (auth.id, "settle") not in db.settle_outbox
    task = result.background
    assert task is not None
    assert (task.func, task.args, task.kwargs) == (auto_refill.check_after_settle, (auth.id, "ws-v1"), {"settings": cfg})
    task.func(*task.args, **task.kwargs)
    assert checks == [("ws-v1", _key(auth.id))]


def test_a_synchronous_settle_on_the_internal_surface_checks_nothing(env: Any, wanted: SimpleNamespace) -> None:
    body, auth, _key_row = prepare(env)
    result = _handle(env, body, _internal(env[3]), synchronous=True)
    assert result.status_code == 200 and result.background is None
    assert (auth.id, "settle") not in env[1].settle_outbox


@pytest.mark.parametrize(("kind", "status", "scheduled"), [
    ("settle", "settled", True),
    ("settle", "refunded", False),
    ("settle", "failed", False),
    ("settle", "pending", False),
    ("refund", "settled", False),
])
def test_only_a_settled_synchronous_settle_schedules_a_check(
    env: Any, kind: str, status: str, scheduled: bool,
) -> None:
    body, _auth, _key_row = prepare(env)
    row = replace(async_tests.row_for(env, body), intent_kind=kind)
    answer = handler.SettlementResponse({}, status_code=200, row=row, status=status)
    handler.schedule_sync_refill(answer, env[3])
    assert (answer.background is not None) is scheduled
    internal = handler.SettlementResponse({}, status_code=200, row=row, status=status)
    handler.schedule_sync_refill(internal, _internal(env[3]))
    assert internal.background is None


def test_a_refund_after_a_synchronous_settle_answer_checks_nothing(
    env: Any, checks: list[tuple[str, str | None]],
) -> None:
    """The check reads the authorization when it runs."""
    body, auth, _key_row = prepare(env)
    refund = copy.deepcopy(body)
    refund["terminal"].update(terminal_kind="refund", charge_micro=0)
    assert call(env, refund, synchronous=True).status_code == 200
    assert auto_refill.check_after_settle(auth.id, "ws-v1", settings=env[3]) is None
    assert checks == []


# auto_refill.check_after_settle and refill_wanted.


def _authorization(**changes: Any) -> GatewayAuthorization:
    base = GatewayAuthorization(
        id="auth-refill", workspace_id=WORKSPACE, key_hash="k", model_id=MODEL, provider="anthropic",
        usage_type=UsageType.CREDITS, estimated_microdollars=306,
    )
    return replace(base, **changes)


@pytest.mark.parametrize(("authorization", "checked"), [
    (None, False),
    (_authorization(settled=False), False),
    (_authorization(settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0), False),
    # A refund with no cost recorded is still a refund.
    (_authorization(settled=True, finalization_outcome="refunded"), False),
    (_authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=0), False),
    (_authorization(settled=True, finalization_outcome="settled", finalized_cost_microdollars=306), True),
])
def test_check_after_settle_checks_only_a_charged_settle(
    monkeypatch: pytest.MonkeyPatch, checks: list[tuple[str, str | None]],
    authorization: GatewayAuthorization | None, checked: bool,
) -> None:
    monkeypatch.setattr(auto_refill, "STORE", SimpleNamespace(get_gateway_authorization=lambda _aid: authorization))
    auto_refill.check_after_settle("auth-refill", WORKSPACE, settings=_combined())
    assert checks == ([(WORKSPACE, _key("auth-refill"))] if checked else [])


def test_a_failed_check_after_settle_is_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def fail(_aid: str) -> GatewayAuthorization:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(auto_refill, "STORE", SimpleNamespace(get_gateway_authorization=fail))
    with caplog.at_level(logging.ERROR):
        assert auto_refill.check_after_settle("auth-refill", WORKSPACE, settings=_combined()) is None
    assert "auto_refill.settle_check_failed" in caplog.text


@pytest.fixture
def setting_reads(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """refill_wanted's store read, counted, over a fresh cache and clock."""
    state = SimpleNamespace(account=None, reads=0, clock=1_000.0, fail=False)

    def read(_workspace_id: str) -> CreditAccount | None:
        state.reads += 1
        if state.fail:
            raise RuntimeError("store unavailable")
        return state.account

    monkeypatch.setattr(auto_refill, "_refill_setting", {})
    monkeypatch.setattr(auto_refill, "STORE", SimpleNamespace(get_credit_account=read))
    monkeypatch.setattr(auto_refill.time, "monotonic", lambda: state.clock)
    return state


@pytest.mark.parametrize(("account", "answer"), [
    (None, False),
    (CreditAccount(workspace_id=WORKSPACE), False),
    (CreditAccount(workspace_id=WORKSPACE, auto_refill_amount_microdollars=1), False),
    (CreditAccount(workspace_id=WORKSPACE, auto_refill_enabled=True), False),
    (CreditAccount(workspace_id=WORKSPACE, auto_refill_enabled=True, auto_refill_amount_microdollars=1), True),
])
def test_refill_wanted_reads_the_setting(setting_reads: SimpleNamespace, account: Any, answer: bool) -> None:
    setting_reads.account = account
    assert auto_refill.refill_wanted(WORKSPACE) is answer


def test_refill_wanted_remembers_an_answer_for_a_while(setting_reads: SimpleNamespace) -> None:
    setting_reads.account = CreditAccount(workspace_id=WORKSPACE)
    assert auto_refill.refill_wanted(WORKSPACE) is False
    setting_reads.account = CreditAccount(
        workspace_id=WORKSPACE, auto_refill_enabled=True, auto_refill_amount_microdollars=1,
    )
    assert auto_refill.refill_wanted(WORKSPACE) is False and setting_reads.reads == 1
    setting_reads.clock += auto_refill.REFILL_SETTING_TTL_SECONDS
    assert auto_refill.refill_wanted(WORKSPACE) is True and setting_reads.reads == 2


def test_refill_wanted_attaches_when_the_read_fails(setting_reads: SimpleNamespace) -> None:
    setting_reads.fail = True
    assert auto_refill.refill_wanted(WORKSPACE) is True
    assert auto_refill.refill_wanted(WORKSPACE) is True and setting_reads.reads == 2


def test_refill_wanted_keeps_its_cache_bounded(setting_reads: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto_refill, "_SETTING_CACHE_CAP", 2)
    auto_refill.refill_wanted("ws-a")
    setting_reads.clock += auto_refill.REFILL_SETTING_TTL_SECONDS
    auto_refill.refill_wanted("ws-b")
    # Full: the expired answer goes first.
    auto_refill.refill_wanted("ws-c")
    assert set(auto_refill._refill_setting) == {"ws-b", "ws-c"}
    # Full of live answers: the cache starts again.
    auto_refill.refill_wanted("ws-d")
    assert set(auto_refill._refill_setting) == {"ws-d"}


# The balance the threshold is compared with (typed_balance.refill_available)
# and the claim that decides the charge (SpannerStore.claim_auto_refill).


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


def _enabled(store: Any) -> CreditAccount:
    account = CreditAccount(
        workspace_id=WORKSPACE, auto_refill_enabled=True,
        auto_refill_threshold_microdollars=10_000_000, auto_refill_amount_microdollars=20_000_000,
    )
    store._write_entity("credit", WORKSPACE, account)
    return account


def _reason() -> str:
    return auto_refill.maybe_charge_after_settle(WORKSPACE, settings=_combined()).reason


def test_a_workspace_whose_leases_hold_its_balance_is_not_below_its_level() -> None:
    """Below the level the check goes on to the payment method, which this
    workspace has none of; above it, it stops."""
    store, database, _key_row = _seed()
    _enabled(store)
    _balance(database, credits=50_000_000, reserved=48_000_000)
    assert _reason() == "no_payment_method"
    _seed_leases(database, WORKSPACE, (("open", ((0, 48_000_000, 0),)),))
    assert _reason() == "above_threshold"


@pytest.mark.parametrize(("held", "reason"), [(0, "claimed"), (48_000_000, "above_threshold")])
def test_the_claim_decides_on_the_balance_the_check_read(held: int, reason: str) -> None:
    """A top-up or grant between the check and the claim cannot charge a card
    whose balance sits unspent in a lease."""
    store, database, _key_row = _seed()
    account = _enabled(store)
    _balance(database, credits=50_000_000, reserved=48_000_000)
    if held:
        _seed_leases(database, WORKSPACE, (("open", ((0, held, 0),)),))
    assert store.claim_auto_refill(account, candidate="refill-key", payload_hash="h")[0] == reason


# The payment-owning drain (services/auto_refill_outbox_drain).


def _drained(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, ending: dict[str, Any] | None, ws: str,
) -> tuple[list[str], dict[str, Any], Any]:
    store, db = fake_store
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
        lambda workspace_id, **_kwargs: calls.append(workspace_id) or auto_refill.AutoRefillOutcome(
            fired=False, reason="above_threshold"),
    )
    drained = refill_drain.drain_auto_refill_outbox(Settings(environment="test", service_surface="control"), limit=10)
    return calls, drained, outbox.get_auto_refill(auth.id)


@pytest.mark.parametrize(("ending", "resolution"), [
    ({"settled": True, "finalization_outcome": "refunded", "finalized_cost_microdollars": 0}, "settlement_uncharged"),
    ({"settled": True, "finalization_outcome": "reaped_snapshot", "finalized_cost_microdollars": 0},
     "settlement_uncharged"),
    # A closed lease's reap with no heartbeat is recorded as settled at no cost.
    ({"settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 0}, "settlement_uncharged"),
    (None, "authorization_missing"),
])
def test_the_drain_charges_nothing_for_a_settle_that_charged_nothing(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, ending: dict[str, Any] | None, resolution: str,
) -> None:
    calls, drained, queued = _drained(fake_store, monkeypatch, ending, "ws-refill-uncharged")
    assert calls == []
    assert drained["outcomes"] == {resolution: 1}
    assert queued is not None and queued.status == "done"


@pytest.mark.parametrize("ending", [
    {"settled": False},
    # Not settled is not uncharged, whatever cost the row shows so far.
    {"settled": False, "finalized_cost_microdollars": 0},
])
def test_the_drain_waits_for_a_settle_not_yet_booked(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, ending: dict[str, Any],
) -> None:
    calls, drained, queued = _drained(fake_store, monkeypatch, ending, "ws-refill-pending")
    assert calls == []
    assert drained["outcomes"] == {"settlement_pending": 1}
    assert queued is not None and queued.status == "pending"


def test_the_drain_checks_after_a_settle_that_charged(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The positive control: the same row, settled with a charge, is checked."""
    ending = {"settled": True, "finalization_outcome": "settled", "finalized_cost_microdollars": 306}
    calls, drained, queued = _drained(fake_store, monkeypatch, ending, "ws-refill-charged")
    assert calls == ["ws-refill-charged"]
    assert drained["outcomes"] == {"above_threshold": 1}
    assert queued is not None and queued.status == "done"


@pytest.mark.parametrize(("result", "delay"), [
    (None, refill_drain.PASS_INTERVAL_SECONDS),
    ({"claimed": 99}, refill_drain.PASS_INTERVAL_SECONDS),
    ({"claimed": 100}, refill_drain.CATCH_UP_INTERVAL_SECONDS),
])
def test_a_full_pass_is_followed_at_once(result: dict[str, Any] | None, delay: float) -> None:
    assert refill_drain.next_pass_delay(result, limit=100) == delay
