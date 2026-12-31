"""The fast path's pilot at the authorize and settle routes
(docs/design/fast-admission-pilot.md): a request in the cohort is held under
a lease and reserves nothing; its terminal goes to the front door and leaves
records; everything else, and every answer but `admitted`, is today's path."""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request

from tests.fakes.spanner import make_fake_store
from tests.test_fastpath_frontdoor import _Door, _transport
from trusted_router import catalog_registry
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, effective_endpoint
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest, GatewaySettleRequest
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.stage_d import tariffs
from trusted_router.storage import configure_store
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_models import CreditAccount, SettleOutboxRow, Workspace

WORKSPACE = "ws-pilot"
MODEL = "anthropic/claude-haiku-4.5"
ADMIT = {"Status": "admitted", "Envelope": "sealed-pilot", "EndOfLife": "2026-10-14T20:00:00Z"}
WON = {"Status": "won", "Kind": "settle", "Charge": 306, "Outcome": "", "Cost": 0, "CostKnown": False}


def _pilot(**overrides: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "service_surface": "internal",
        "serving_region": "us-central1",
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": WORKSPACE,
        "settle_outbox_enabled": True,
    }
    options.update(overrides)
    return Settings(_env_file=None, **options)


def _seed() -> tuple[Any, Any, Any]:
    store, database = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    workspace = Workspace(id=WORKSPACE, name="Pilot", owner_user_id="user-pilot")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 50_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id, name="pilot-key", creator_user_id=workspace.owner_user_id,
    )
    configure_store(store)
    return store, database, key


def _credit(database: Any) -> dict[str, Any]:
    return dict(database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)])


def _request(*, boot: bool = True) -> Request:
    headers = [(b"x-tr-boot-auth", b"kid=boot-pilot,sig=x")] if boot else []
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


def _body(key_hash: str, **overrides: Any) -> GatewayAuthorizeRequest:
    options: dict[str, Any] = {
        "api_key_hash": key_hash,
        "model": MODEL,
        "estimated_input_tokens": 100,
        "max_output_tokens": 100,
        "stream": False,
        "route_type": "chat.completions",
    }
    options.update(overrides)
    return GatewayAuthorizeRequest(**options)


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> _Door:
    """One front door, answering admitted and won, standing in for the fleet."""
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    door = _Door({"/v1/authorize": ADMIT, "/v1/settle": dict(WON), "/v1/refund": {"Status": "won", "Kind": "refund", "Charge": 0}})
    # Route tests use immediate mock responses; deadline behavior has its own
    # advancing-clock tests in test_fastpath_frontdoor.py.
    client = fd.FrontDoorClient(lambda _budget: ("10.0.0.1:8080",), timeout_seconds=60.0, clock=lambda: 0.0, transport=_transport({"10.0.0.1:8080": door}))
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return door


def _settle_body(authorized: dict[str, Any], *, success: bool = True) -> GatewaySettleRequest:
    return GatewaySettleRequest(
        authorization_id=authorized["authorization_id"],
        actual_input_tokens=90,
        actual_output_tokens=40,
        request_id="req-pilot",
        finish_reason="stop",
        status="success" if success else "error",
        streamed=False,
        elapsed_seconds=1.0,
        selected_model=MODEL,
        selected_endpoint=authorized["endpoint_id"],
        error_status=None if success else 502,
        error_type=None if success else "provider_error",
    )


@pytest.mark.parametrize("cells", [
    {}, {"fastpath_cells": "us-central1=10.128.0.0/20"},
    {"fastpath_cells": "us-east4=10.150.0.0/20,us-central1=10.128.0.0/20", "fastpath_pilot_regions": "us-central1,us-east4"},
    {"fastpath_cells": "us-east4=10.150.0.0/20,us-central1=10.128.0.0/20", "fastpath_pilot_regions": "us-central1,us-east4",
     "serving_region": "us-east4", "primary_region": "us-central1"},
], ids=["no list", "its own", "of two", "of two, not the primary one"])
def test_a_request_in_the_cohort_is_held_under_a_lease_and_reserves_nothing(door: _Door, cells: dict[str, str]) -> None:
    store, database, key = _seed()
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(**cells))["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None
    assert authorization.fastpath_envelope == "sealed-pilot"
    assert authorization.fastpath_end_of_life == "2026-10-14T20:00:00Z"
    # The scope row holds nothing: today's idempotency scope, no hold.
    assert authorization.credit_reservation_id is not None
    scope_row = database.reservations[authorization.credit_reservation_id]
    assert scope_row["credit_reserved_micro"] == 0 and scope_row["key_reserved_micro"] == 0
    assert scope_row["authorization_id"] == authorization.id
    assert _credit(database)["reserved"] == 0
    path, sent = door.seen[0]
    assert path == "/v1/authorize"
    assert sent["Workspace"] == WORKSPACE and sent["Request"] == authorization.id
    assert sent["Estimate"] == authorization.estimated_microdollars > 0
    assert sent["Stream"] is False
    assert sent["Boot"] == base64.b64encode(b"boot-pilot").decode()


def test_a_leased_authorization_replays_by_its_idempotency_key_and_gives_the_second_hold_back(door: _Door) -> None:
    """The enclave retries an authorize with the same key after a lost
    answer, and a client may present one: the stored authorization answers,
    no second row is written, and the hold the retry took is refunded."""
    store, database, key = _seed()
    for presented in ("tr-gateway-" + "ab" * 16, "client-order-42"):
        body = _body(key.hash, idempotency_key=presented)
        first = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
        seen_before = len(door.seen)
        again = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
        assert again["authorization_id"] == first["authorization_id"]
        assert again.get("idempotent_replay") is True
        authorization = store.get_gateway_authorization(first["authorization_id"])
        assert authorization is not None and authorization.fastpath_envelope == "sealed-pilot"
        assert authorization.idempotency_key == presented
        # The retry was admitted by the front door, then its hold refunded.
        assert [path for path, _sent in door.seen[seen_before:]] == ["/v1/authorize", "/v1/refund"]
        assert _credit(database)["reserved"] == 0
    # A different body under a used key is a mismatch, as today, and the
    # hold the mismatching attempt took is given back.
    seen_before = len(door.seen)
    with pytest.raises(Exception, match="") as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key="client-order-42", max_output_tokens=7), _pilot())
    assert getattr(caught.value, "status_code", None) == 409
    assert [path for path, _sent in door.seen[seen_before:]] == ["/v1/authorize", "/v1/refund"]


def test_one_idempotency_scope_across_both_admission_paths(door: _Door) -> None:
    """A key first used on today's path (the front door busy) then admitted,
    and a key first admitted then taking today's path: one authorization
    either way."""
    store, database, key = _seed()
    # Today's path first: the front door is busy.
    door.answers["/v1/authorize"] = {"Status": "busy"}
    body = _body(key.hash, idempotency_key="reserved-first")
    first = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
    assert store.get_gateway_authorization(first["authorization_id"]).fastpath_envelope is None
    door.answers["/v1/authorize"] = dict(ADMIT)
    again = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
    assert again["authorization_id"] == first["authorization_id"] and again.get("idempotent_replay") is True
    assert [path for path, _sent in door.seen[-2:]] == ["/v1/authorize", "/v1/refund"]
    # The pilot first: then the front door is busy on the retry.
    body = _body(key.hash, idempotency_key="leased-first")
    leased = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
    assert store.get_gateway_authorization(leased["authorization_id"]).fastpath_envelope == "sealed-pilot"
    door.answers["/v1/authorize"] = {"Status": "busy"}
    reserved_before = _credit(database)["reserved"]
    again = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
    assert again["authorization_id"] == leased["authorization_id"] and again.get("idempotent_replay") is True
    assert _credit(database)["reserved"] == reserved_before, "no second hold on today's path"
    # And a differing body under the leased key on today's path is 409.
    with pytest.raises(Exception, match="") as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key="leased-first", max_output_tokens=7), _pilot())
    assert getattr(caught.value, "status_code", None) == 409


def test_turning_the_pilot_off_keeps_replay_protection_for_leased_keys(door: _Door) -> None:
    store, database, key = _seed()
    body = _body(key.hash, idempotency_key="leased-then-off")
    leased = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
    reserved_before = _credit(database)["reserved"]
    again = gateway._authorize_gateway_sync(_request(), body, _pilot(fastpath_pilot_enabled=False))["data"]
    assert again["authorization_id"] == leased["authorization_id"] and again.get("idempotent_replay") is True
    assert _credit(database)["reserved"] == reserved_before
    with pytest.raises(Exception, match="") as caught:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key="leased-then-off", max_output_tokens=7), _pilot(fastpath_pilot_enabled=False),
        )
    assert getattr(caught.value, "status_code", None) == 409


@pytest.mark.parametrize(
    ("settings", "body_overrides", "request_boot"),
    [
        (_pilot(fastpath_pilot_enabled=False), {}, True),
        (_pilot(fastpath_pilot_workspaces="ws-other"), {}, True),
        (_pilot(fastpath_pilot_regions="europe-west4"), {}, True),
        # Its edge admits, and its own cell is on trial.
        (_pilot(fastpath_pilot_regions="us-central1,us-east4", fastpath_cells="us-east4=10.150.0.0/20"), {}, True),
        # No region has both.
        (_pilot(fastpath_pilot_regions="us-central1", fastpath_cells="us-east4=10.150.0.0/20"), {}, True),
        # The primary region is on trial, and this control plane is another's.
        (_pilot(serving_region="us-east4", primary_region="us-central1"), {}, True),
        (_pilot(serving_region="us-east4", primary_region="us-central1",
                fastpath_cells="us-central1=10.128.0.0/20,us-east4=10.150.0.0/20"), {}, True),
        (_pilot(), {"stream": True}, True),
        (_pilot(), {}, False),
    ],
    ids=["disabled", "workspace", "region", "no_cell", "no_region", "not_primary", "not_primary_with_cells", "stream", "no_boot"],
)
def test_a_request_outside_the_cohort_reserves_as_today(
    door: _Door, settings: Settings, body_overrides: dict[str, Any], request_boot: bool,
) -> None:
    store, database, key = _seed()
    data = gateway._authorize_gateway_sync(_request(boot=request_boot), _body(key.hash, **body_overrides), settings)["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None
    assert authorization.fastpath_envelope is None
    assert authorization.credit_reservation_id is not None
    assert _credit(database)["reserved"] == authorization.estimated_microdollars > 0
    assert door.seen == []


@pytest.mark.parametrize("status", ["off", "busy", "invalid", "failed"])
def test_every_front_door_answer_but_admitted_reserves_as_today(door: _Door, status: str) -> None:
    store, database, key = _seed()
    door.answers["/v1/authorize"] = {"Status": status}
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert _credit(database)["reserved"] == authorization.estimated_microdollars > 0
    assert len(door.seen) == 1


def test_a_front_door_that_cannot_be_reached_reserves_as_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    client = fd.FrontDoorClient(lambda _budget: ("10.0.0.9:8080",), timeout_seconds=60.0, transport=_transport({}, down={"10.0.0.9:8080"}))
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    store, database, key = _seed()
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert _credit(database)["reserved"] > 0


def test_the_settle_of_a_leased_request_goes_to_the_front_door_and_leaves_records(door: _Door) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    credit_before = _credit(database)

    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]

    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "settled"
    assert authorization.finalized_cost_microdollars is not None and authorization.finalized_cost_microdollars > 0
    path, sent = door.seen[1]
    assert path == "/v1/settle"
    assert sent["Envelope"] == "sealed-pilot"
    assert sent["Charge"] == authorization.finalized_cost_microdollars
    assert json.loads(base64.b64decode(sent["Money"])) == {
        "charge": authorization.finalized_cost_microdollars,
        "estimate": authorization.estimated_microdollars,
    }
    full = json.loads(base64.b64decode(sent["Full"]))
    assert full["boot"] == base64.b64encode(b"boot-pilot").decode()
    assert full["authorization_id"] == authorization.id and full["kind"] == "settle"
    # No credit moved here: the lease booked the usage. The key's usage and
    # window counters are booked, as today's settle books them.
    assert _credit(database) == credit_before
    key_row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert key_row["usage"] == authorization.finalized_cost_microdollars and key_row["reserved"] == 0
    assert key_row["day_usage"] == key_row["month_usage"] == authorization.finalized_cost_microdollars
    # The scope row held nothing and is claimed with the records.
    (scope_row,) = database.reservations.values()
    assert scope_row["settled"] and scope_row["credit_reserved_micro"] == 0 and scope_row["key_reserved_micro"] == 0
    activity = [json.loads(row["payload"]) for row in database.operational_analytics_outbox]
    assert [(row["request_id"], row["workspace_id"]) for row in activity] == [("req-pilot", WORKSPACE)]
    assert data["settled"] is True


def test_a_second_settle_of_a_leased_request_is_a_replay(door: _Door) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    first = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    again = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert again["authorization_id"] == first["authorization_id"] and again["settled"] is True
    assert len([path for path, _sent in door.seen if path == "/v1/settle"]) == 1
    assert len(database.operational_analytics_outbox) == 1


def _refund_boot(sent: dict[str, Any]) -> bytes:
    """The boot a refund's money fields state, which the auditor reads from
    the drain log (fastpath/internal/auditor, bootOf)."""
    return base64.b64decode(json.loads(base64.b64decode(sent["Money"]))["boot"])


def test_the_refund_of_a_leased_request_goes_to_the_front_door_and_records_a_refund(door: _Door) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    credit_before = _credit(database)
    gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=_pilot())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "refunded"
    path, sent = door.seen[1]
    assert path == "/v1/refund" and sent["Envelope"] == "sealed-pilot"
    assert _refund_boot(sent) == b"boot-pilot"
    assert _credit(database) == credit_before
    assert database.operational_analytics_outbox == []
    # The provider-error benchmark rides with the refund, as today.
    benchmarks = [json.loads(row["payload"]) if isinstance(row.get("payload"), str) else row for row in database.analytics_outbox]
    assert len(benchmarks) == 1, benchmarks
    intents = [row for row in database.settle_outbox.values() if row["authorization_id"] == authorization.id]
    assert len(intents) == 1 and intents[0]["intent_kind"] == "refund" and intents[0]["auto_refill_workspace_id"] is None


@pytest.mark.parametrize(("success", "want_path"), [(True, "/v1/settle"), (False, "/v1/refund")], ids=["settle", "refund"])
def test_forward_terminal_preserves_terminal_kind(door: _Door, success: bool, want_path: str) -> None:
    """Forwarding a terminal keeps the settle or refund kind on the drain-log path."""
    from trusted_router.services import fastpath_settle

    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    door.answers["/v1/settle"] = {"Status": "recorded"}
    door.answers["/v1/refund"] = {"Status": "recorded"}
    with pytest.raises(fastpath_settle.Undecided):
        fastpath_settle.forward_terminal(
            gateway._fastpath_client,
            authorization,
            success=success,
            charge=306 if success else 0,
            generation=None,
        )
    path, _sent = door.seen[-1]
    assert path == want_path


def test_a_front_door_that_cannot_take_the_terminal_leaves_it_durable_and_pending(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    down = fd.FrontDoorClient(lambda _budget: ("10.0.0.9:8080",), timeout_seconds=60.0, transport=_transport({}, down={"10.0.0.9:8080"}))
    monkeypatch.setattr(gateway, "_fastpath_client", down)
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable" and data["settled"] is False
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and not authorization.settled
    assert _pending_intents(database, authorization.id)[0]["status"] == "pending"


def test_the_records_say_what_the_owner_decided_not_what_the_route_priced(door: _Door) -> None:
    store, _database, key = _seed()  # noqa: F841 - the database is read below
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": 7}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalized_cost_microdollars == 7
    activity = [json.loads(row["payload"]) for row in _database.operational_analytics_outbox]
    assert [row["total_cost_microdollars"] for row in activity] == [7]
    intents = [row for row in _database.settle_outbox.values() if row["authorization_id"] == authorization.id]
    # The intent froze the priced charge before the front door answered; the
    # authorization and the records carry what the owner decided.
    assert len(intents) == 1 and intents[0]["status"] == "done" and intents[0]["actual_cost_micro"] == 306
    assert intents[0]["auto_refill_workspace_id"] == WORKSPACE
    assert _database.gateway_authorizations[authorization.id]["terminal_at"] is not None


def test_a_lease_closed_before_the_terminal_records_the_disposition(door: _Door) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {
        "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 5, "CostKnown": True, "SnapshotSeq": 1,
        "Snapshot": {
            "counts": {
                "input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
            },
            "endpoint": authorized["endpoint_id"],
            "charge": 5,
        },
    }
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert authorization.finalization_outcome == "reaped_snapshot" and authorization.finalized_cost_microdollars == 5
    # A settle answered with a refunded disposition records a refund, no generation.
    second = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}
    activity_before = len(database.operational_analytics_outbox)
    gateway._settle_gateway_authorization(_settle_body(second), success=True, settings=_pilot())
    refunded = store.get_gateway_authorization(second["authorization_id"])
    assert refunded is not None and refunded.settled and refunded.finalization_outcome == "refunded"
    assert len(database.operational_analytics_outbox) == activity_before
    # A refund answered with a booking has no generation to write: pending.
    third = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/refund"] = {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True}
    data = gateway._settle_gateway_authorization(_settle_body(third, success=False), success=False, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable"
    open_row = store.get_gateway_authorization(third["authorization_id"])
    assert open_row is not None and not open_row.settled


def test_a_terminal_that_lost_to_another_kind_is_pending_not_recorded(door: _Door) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/refund"] = {"Status": "won", "Kind": "settle", "Charge": 306}
    data = gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable"
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and not authorization.settled
    assert _pending_intents(database, authorization.id)[0]["intent_kind"] == "refund"


def _pending_intents(database: Any, authorization_id: str) -> list[dict[str, Any]]:
    return [row for row in database.settle_outbox.values() if row["authorization_id"] == authorization_id]


@pytest.mark.parametrize("status", ["recorded", "invalid", "failed", "something_new"])
def test_a_terminal_the_fast_path_has_not_decided_is_durable_and_pending(door: _Door, status: str) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": status}
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert data["settled"] is False and data["disposition"] == "intent_durable"
    assert data["finalization_outcome"] == "pending" and "generation_id" not in data
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and not authorization.settled
    intents = _pending_intents(database, authorization.id)
    assert len(intents) == 1 and intents[0]["status"] == "pending" and intents[0]["intent_kind"] == "settle"
    assert database.operational_analytics_outbox == []


def test_the_intent_is_durable_before_the_front_door_is_asked(door: _Door) -> None:
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    seen_pending: list[bool] = []
    original = door.answers["/v1/settle"]

    class _Peek(dict):  # the door's answer is read when the request arrives
        def __getitem__(self, path: str) -> Any:
            if path == "/v1/settle":
                seen_pending.append(bool(_pending_intents(database, authorized["authorization_id"])))
            return super().__getitem__(path)

    door.answers = _Peek({"/v1/settle": original, "/v1/authorize": ADMIT})
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    assert seen_pending == [True]
    row = _pending_intents(database, authorized["authorization_id"])[0]
    assert row["status"] == "done"
    settled_row = store.get_gateway_authorization(authorized["authorization_id"])
    assert settled_row is not None and settled_row.settled


def test_a_reap_that_lands_before_the_intent_answers_the_refund_and_asks_no_front_door(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settle read the leased authorization unsettled; the reaper then
    finalized it, expired and holding nothing, as the lease released it,
    before the intent was enqueued. The settle answers the stored refund and
    forwards no charge the records would never show; the drain marks its
    intent done."""
    import datetime as dt

    from trusted_router.services import fastpath_settle, settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    now = dt.datetime.now(dt.UTC)
    database.gateway_authorizations[authorization.id]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
    database.reservations[authorization.credit_reservation_id]["expires_at"] = now - dt.timedelta(seconds=1)
    outbox = gateway.spanner_settle_outbox()
    reaped: list[str] = []
    door.answers["/v1/disposition"] = {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}

    class _ReapFirst:
        def __getattr__(self, name: str) -> Any:
            return getattr(outbox, name)

        def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            leased = [aid for aid, _hold in store.expired_leased_authorizations(now=now, limit=10)]
            reaped.extend(fastpath_settle.reconcile_reaped(
                gateway._fastpath_front_door(_pilot()), store, aid, now=now, grace_seconds=300,
            ) for aid in leased)
            return outbox.enqueue(*args, **kwargs)

    monkeypatch.setattr(gateway, "spanner_settle_outbox", lambda: _ReapFirst())
    doors_before = len(door.seen)
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert reaped == [fastpath_settle.RECONCILED_REFUND], "the reaper finalized the leased authorization first"
    assert [path for path, _sent in door.seen[doors_before:]] == ["/v1/disposition"], "no charge is forwarded"
    doors_before = len(door.seen)
    assert data["already_settled"] is True and data["finalization_outcome"] == "refunded"
    reaped_row = store.get_gateway_authorization(authorization.id)
    assert reaped_row is not None and reaped_row.finalization_outcome == "refunded"
    assert _credit(database)["reserved"] == 0 and _credit(database)["total_usage"] == 0
    monkeypatch.undo()
    row = _pending_intents(database, authorization.id)[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    settle_outbox_drain.drain_settle_outbox(10)
    assert len(door.seen) == doors_before
    assert _pending_intents(database, authorization.id)[0]["status"] == "done"


def _expiry(row: dict[str, Any]) -> Any:
    import datetime as dt

    value = row["expires_at"]
    return value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def test_an_abandoned_leased_authorization_is_reaped_on_todays_schedule(door: _Door) -> None:
    """A leased authorization that never sees a terminal expires as today's
    does: the reaper asks its lease, which released it, and finalizes it
    refunded, holding nothing, so no unsettled reservation outlives it (the
    resharders count those)."""
    import datetime as dt

    from trusted_router.services import fastpath_settle

    store, database, key = _seed()
    body = _body(key.hash)
    lives = dt.timedelta(seconds=gateway._authorization_ttl_seconds(body.route_type))
    began = dt.datetime.now(dt.UTC)
    leased = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
    then = dt.datetime.now(dt.UTC)
    door.answers["/v1/authorize"] = {"Status": "busy"}
    control = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    leased_auth = store.get_gateway_authorization(leased["authorization_id"])
    control_auth = store.get_gateway_authorization(control["authorization_id"])
    assert leased_auth is not None and leased_auth.fastpath_envelope == "sealed-pilot"
    assert control_auth is not None and control_auth.fastpath_envelope is None
    leased_expiry = _expiry(database.reservations[leased_auth.credit_reservation_id])
    control_expiry = _expiry(database.reservations[control_auth.credit_reservation_id])
    assert began + lives <= leased_expiry <= then + lives
    assert then + lives <= control_expiry <= dt.datetime.now(dt.UTC) + lives
    database.gateway_authorizations[leased_auth.id]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
    after = max(leased_expiry, control_expiry) + dt.timedelta(seconds=1)
    result = store.reap_expired_reservations_result(now=after, limit=10)
    assert result.count == 1 and result.leased == 0
    leased_ids = [aid for aid, _hold in store.expired_leased_authorizations(now=after, limit=10)]
    assert leased_ids == [leased_auth.id]
    door.answers["/v1/disposition"] = {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}
    outcomes = fastpath_settle.reconcile_each(
        gateway._fastpath_front_door(_pilot()), store, leased_ids, now=after, grace_seconds=300,
    )
    assert outcomes == {leased_auth.id: fastpath_settle.RECONCILED_REFUND}
    for authorization_id in (leased_auth.id, control_auth.id):
        reaped = store.get_gateway_authorization(authorization_id)
        assert reaped is not None and reaped.settled and reaped.finalization_outcome == "refunded"
    assert not [row for row in database.reservations.values() if not row["settled"]]
    assert _credit(database)["reserved"] == 0 and _credit(database)["total_usage"] == 0


def test_a_pending_intent_keeps_the_reaper_off_a_leased_authorization(door: _Door) -> None:
    """Enqueued first, the intent fences the reaper: an expired leased
    authorization with a pending intent is left for the terminal."""
    import datetime as dt

    store, database, key = _seed()
    door.answers["/v1/settle"] = {"Status": "recorded"}
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable"
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and not authorization.settled
    now = dt.datetime.now(dt.UTC)
    database.reservations[authorization.credit_reservation_id]["expires_at"] = now - dt.timedelta(seconds=1)
    database.gateway_authorizations[authorization.id]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
    result = store.reap_expired_reservations_result(now=now, limit=10)
    # Neither scan returns a guarded leased row.
    assert result.count == 0 and result.leased == 0 and result.not_eligible == 0
    assert store.expired_leased_authorizations(now=now, limit=10) == []
    still = store.get_gateway_authorization(authorization.id)
    assert still is not None and not still.settled


def test_a_record_failure_after_a_decided_terminal_is_left_to_the_drain(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router import storage_gcp

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    original = storage_gcp.SpannerStore.typed_finalize_leased_result
    calls = {"n": 0}

    def flaky(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise DeadlineExceeded("spanner")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", flaky)
    data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable"
    row = _pending_intents(database, authorized["authorization_id"])[0]
    assert row["status"] == "pending"
    # The drain finishes it with the records, and the row is done.
    from trusted_router.services import settle_outbox_drain

    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    settle_outbox_drain.drain_settle_outbox(10)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled
    assert _pending_intents(database, authorization.id)[0]["status"] == "done"
    assert database.gateway_authorizations[authorization.id]["terminal_at"] is not None


def test_the_drain_marks_a_losing_intent_done_without_asking_the_front_door(door: _Door) -> None:
    from trusted_router.services import settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    # A sibling refund intent, pending, for the same authorization (the
    # done settle row has no body any more; a pending row carries one).
    database.settle_outbox[(authorized["authorization_id"], "refund")] = dict(
        database.settle_outbox[(authorized["authorization_id"], "settle")],
        intent_kind="refund", status="pending", actual_cost_micro=0, next_attempt_at="2020-01-01T00:00:00Z",
        lease_owner=None, leased_until=None, attempts=0, terminal_at=None,
        settle_body=_settle_body(authorized, success=False).model_dump_json(exclude_none=True),
        selected_usage_type="Credits", settle_origin="typed",
    )
    doors_before = len(door.seen)
    settle_outbox_drain.drain_settle_outbox(10)
    assert len(door.seen) == doors_before
    assert database.settle_outbox[(authorized["authorization_id"], "refund")]["status"] == "done"
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.finalization_outcome == "settled"


def test_the_drain_parks_a_leased_intent_when_the_store_is_away(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router import storage_gcp
    from trusted_router.services import settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    door.answers["/v1/settle"] = dict(WON)

    def away(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise DeadlineExceeded("spanner")

    monkeypatch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", away)
    row = _pending_intents(database, authorized["authorization_id"])[0]
    attempts_before = row.get("attempts") or 0
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    settle_outbox_drain.drain_settle_outbox(10)
    row = _pending_intents(database, authorized["authorization_id"])[0]
    assert row["status"] == "pending" and (row.get("attempts") or 0) == attempts_before
    assert not (store.get_gateway_authorization(authorized["authorization_id"]) or authorization_absent()).settled


def authorization_absent() -> Any:
    raise AssertionError("the authorization row is gone")


def test_the_drain_finishes_a_leased_intent_the_front_door_decides_later(door: _Door) -> None:
    from trusted_router.services import settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    row = _pending_intents(database, authorized["authorization_id"])[0]
    assert row["status"] == "pending"
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"  # due now
    # Still undecided: the row stays pending for a later pass.
    settle_outbox_drain.drain_settle_outbox(10)
    assert _pending_intents(database, authorized["authorization_id"])[0]["status"] == "pending"
    open_row = store.get_gateway_authorization(authorized["authorization_id"])
    assert open_row is not None and not open_row.settled
    # Decided at last: the records are written and the row is done.
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": 306}
    row = _pending_intents(database, authorized["authorization_id"])[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = None
    row["leased_until"] = None
    settle_outbox_drain.drain_settle_outbox(10)
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None and authorization.settled and authorization.finalized_cost_microdollars == 306
    assert _pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    assert len(database.operational_analytics_outbox) == 1
    assert database.gateway_authorizations[authorization.id]["terminal_at"] is not None
    assert _credit(database)["reserved"] == 0


def test_the_drain_parks_an_undecided_leased_intent_without_spending_an_attempt(door: _Door) -> None:
    """The fast path decides a terminal by the time its lease closes, hours
    after an owner crash, and later where the lease waits for a person. An
    intent it has not decided never spends an attempt toward dead."""
    from trusted_router.services import settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    row = _pending_intents(database, authorized["authorization_id"])[0]
    attempts_before = row.get("attempts") or 0
    for _pass in range(10):
        row["next_attempt_at"] = "2020-01-01T00:00:00Z"
        row["lease_owner"] = None
        row["leased_until"] = None
        settle_outbox_drain.drain_settle_outbox(10)
        row = _pending_intents(database, authorized["authorization_id"])[0]
        assert row["status"] == "pending" and (row.get("attempts") or 0) == attempts_before
    assert row["last_error"] == "fast path undecided"
    assert row["next_attempt_at"] > "2020-01-01T00:00:00Z"
    assert not (store.get_gateway_authorization(authorized["authorization_id"]) or authorization_absent()).settled
    # Older than three hours: no attempt either, and a note of its own.
    row["created_at"] = "2020-01-01T00:00:00Z"
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    settle_outbox_drain.drain_settle_outbox(10)
    row = _pending_intents(database, authorized["authorization_id"])[0]
    assert row["status"] == "pending" and (row.get("attempts") or 0) == attempts_before
    assert row["last_error"] == "fast path undecided for over three hours"


@pytest.mark.parametrize(
    ("age_seconds", "parked_seconds"),
    [
        # Just written, by a slow owner: asked again within the second,
        # before the row's age reaches the drain health's five seconds.
        (0.4, 1),
        (2.9, 2),
        (40.0, 40),
        # An owner that is gone: the wait stops growing at five minutes.
        (3600.0, 300),
    ],
)
def test_an_undecided_leased_intent_is_asked_again_after_as_long_as_it_has_waited(
    door: _Door, monkeypatch: pytest.MonkeyPatch, age_seconds: float, parked_seconds: int,
) -> None:
    """An unresolved row's age is in the drain's published health, and a p95
    over five seconds closes async admission for every workspace: a young
    row parked for minutes did that (2026-11-16). The wait is the row's age,
    at least a second and at most five minutes. The age is given and the
    park's argument read, so no clock decides the result."""
    from trusted_router.services import settle_outbox_drain
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    _store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    row = _pending_intents(database, authorized["authorization_id"])[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"  # due now
    row["lease_owner"] = None
    row["leased_until"] = None
    parks: list[tuple[str, int]] = []
    park = SpannerSettleOutbox.park

    def recording(self: Any, *args: Any, **kwargs: Any) -> bool:
        parks.append((kwargs["note"], kwargs["retry_after_seconds"]))
        return park(self, *args, **kwargs)

    monkeypatch.setattr(SpannerSettleOutbox, "park", recording)
    monkeypatch.setattr(settle_outbox_drain, "_row_age_seconds", lambda _row: age_seconds)
    settle_outbox_drain.drain_settle_outbox(10)
    assert parks == [("fast path undecided", parked_seconds)]
    row = _pending_intents(database, authorized["authorization_id"])[0]
    assert row["status"] == "pending" and row["last_error"] == "fast path undecided"
    assert row["next_attempt_at"] > "2020-01-01T00:00:00Z"


def test_an_undecided_leased_intents_wait_reads_the_rows_creation_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.services import settle_outbox_apply, settle_outbox_drain

    now = dt.datetime(2026, 12, 16, 8, 30, 12, 531250, tzinfo=dt.UTC)

    class DateTime(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> dt.datetime:
            assert tz is dt.UTC
            return now

    monkeypatch.setattr(settle_outbox_apply, "dt", SimpleNamespace(datetime=DateTime, UTC=dt.UTC))

    def wait(created_at: str) -> int:
        row = SettleOutboxRow(
            authorization_id="a", intent_kind="settle", settle_origin="typed", reservation_id=None,
            actual_cost_micro=0, selected_endpoint_id=None, model_id=None, selected_usage_type=None,
            settle_body=None, created_at=created_at,
        )
        return settle_outbox_drain._leased_undecided_park_seconds(row)

    def ago(seconds: int) -> str:
        return (now - dt.timedelta(seconds=seconds)).isoformat()

    # No readable creation time waits the longest.
    assert wait("") == wait("not a time") == 300
    # A creation time ahead of this clock is a row just written.
    assert wait(ago(-30)) == 1
    assert wait(ago(100).replace("+00:00", "Z")) == 100
    assert (wait(ago(299)), wait(ago(301))) == (299, 300)
    assert wait(ago(7200)) == 300


@pytest.mark.parametrize("bad_created_at", ["", "not a time", None])
def test_unreadable_creation_time_turns_undecided_leased_apply_into_error(
    door: _Door, monkeypatch: pytest.MonkeyPatch, bad_created_at: Any,
) -> None:
    from dataclasses import replace

    from trusted_router import config as tr_config
    from trusted_router.services import settle_outbox_drain
    from trusted_router.services.settle_outbox_apply import (
        ApplyOutcome,
        LeasedUndecidedExpiredOutcome,
        apply_frozen_settle,
    )
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    raw_row = _pending_intents(database, authorized["authorization_id"])[0]
    raw_row["created_at"] = "" if bad_created_at is None else bad_created_at
    raw_row["attempts"] = 7
    outbox = SpannerSettleOutbox(database, store._param_types)
    persisted = outbox.get(authorized["authorization_id"], "settle")
    assert persisted is not None
    if bad_created_at is None:
        persisted = replace(persisted, created_at=bad_created_at)
    monkeypatch.setattr(tr_config, "get_settings", _pilot)
    outcome = apply_frozen_settle(persisted)
    assert outcome == ApplyOutcome.ERROR
    assert isinstance(outcome, LeasedUndecidedExpiredOutcome)
    auth = store.get_gateway_authorization(authorized["authorization_id"])
    assert auth is not None and auth.settled is False

    # The overdue alert cannot report it, so it is not kept waiting: this was its last attempt.
    settle_outbox_drain._resolve_row(outbox, persisted, outcome, error_note=None)
    after = outbox.get(authorized["authorization_id"], "settle")
    assert after is not None
    assert (after.status, after.attempts, after.lease_owner) == ("dead", 8, None)


@pytest.mark.parametrize("frontdoor_mode", ["recorded", "failed", "unreachable"])
def test_an_old_undecided_leased_intent_keeps_its_last_attempt(
    door: _Door, monkeypatch: pytest.MonkeyPatch, frontdoor_mode: str,
) -> None:
    """It is asked again five minutes later, however the front door failed to decide it."""
    from trusted_router import storage_gcp_settle_outbox
    from trusted_router.services import settle_outbox_apply, settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = authorized["authorization_id"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())

    pinned_now = dt.datetime(2026, 10, 6, 4, 0, 0, tzinfo=dt.UTC)
    pinned_now_iso = pinned_now.isoformat().replace("+00:00", "Z")
    expected_next_iso = (pinned_now + dt.timedelta(seconds=300)).isoformat().replace("+00:00", "Z")
    created_iso = (pinned_now - dt.timedelta(seconds=3 * 3600 + 60)).isoformat().replace("+00:00", "Z")

    class _PinnedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> dt.datetime:
            return pinned_now if tz is not None else pinned_now.replace(tzinfo=None)

    pinned_dt_mod = SimpleNamespace(datetime=_PinnedDateTime, UTC=dt.UTC)
    monkeypatch.setattr(settle_outbox_apply, "dt", pinned_dt_mod)
    monkeypatch.setattr(settle_outbox_drain, "dt", pinned_dt_mod)
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: pinned_now_iso)

    if frontdoor_mode == "failed":
        door.answers["/v1/settle"] = {"Status": "failed"}
    elif frontdoor_mode == "unreachable":
        monkeypatch.setattr(gateway, "_fastpath_front_door", lambda _s: None)

    row = _pending_intents(database, auth_id)[0]
    row["created_at"] = created_iso
    row["attempts"] = 7
    row["last_error"] = "fast path undecided"
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = None
    row["leased_until"] = None

    asked = len(door.seen)
    settle_outbox_drain.drain_settle_outbox(10)
    assert len(door.seen) == asked + (frontdoor_mode != "unreachable")
    row = _pending_intents(database, auth_id)[0]
    assert (row["status"], row["attempts"], row["lease_owner"], row["leased_until"]) == ("pending", 7, None, None)
    assert row["last_error"] == "fast path undecided for over three hours"
    assert row["next_attempt_at"] == expected_next_iso
    assert not (store.get_gateway_authorization(auth_id) or authorization_absent()).settled


def test_leased_try_that_had_decision_and_then_failed_spends_an_attempt(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When forward_terminal returns a decision and finalization fails after it,
    the try still spends an attempt and moves an eighth attempt to dead."""
    from trusted_router import storage_gcp
    from trusted_router.services import settle_outbox_drain

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = authorized["authorization_id"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())

    row = _pending_intents(database, auth_id)[0]
    charge = int(row["actual_cost_micro"])
    row["created_at"] = "2020-01-01T00:00:00Z"
    row["attempts"] = 7
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = None
    row["leased_until"] = None

    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": charge}

    finalized: list[str] = []

    def fail_finalize(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        finalized.append(authorization_id)
        raise RuntimeError("post-decision finalize failure")

    monkeypatch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", fail_finalize)
    alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    settle_outbox_drain.drain_settle_outbox(10)
    assert finalized == [auth_id]
    row = database.settle_outbox[(auth_id, "settle")]
    assert row["status"] == "dead"
    assert row["attempts"] == 8
    assert len(alerts) == 1
    assert alerts[0][1]["fingerprint"] == ["settle-outbox", "exhausted-retries"]


def test_an_old_undecided_leased_intent_settles_once_it_is_decided(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However often it was asked before: more than the eight attempts of a failing one."""
    from trusted_router import storage_gcp_settle_outbox
    from trusted_router.services import settle_outbox_drain
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = authorized["authorization_id"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    row = database.settle_outbox[(auth_id, "settle")]
    expected_charge = int(row["actual_cost_micro"])
    assert expected_charge > 0
    row["created_at"] = "2020-01-01T00:00:00Z"
    due = "2020-01-01T00:00:00Z"
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: "2100-01-01T00:00:00Z")
    for asked in range(12):
        door.answers["/v1/settle"] = {"Status": "failed"} if asked % 2 else {"Status": "recorded"}
        row["next_attempt_at"] = due
        sent = len(door.seen)
        settle_outbox_drain.drain_settle_outbox(10)
        assert len(door.seen) == sent + 1
        row = database.settle_outbox[(auth_id, "settle")]
        # Put back for the next try, with nothing for this test to clear.
        assert (row["status"], row["attempts"], row["lease_owner"], row["leased_until"]) == ("pending", 0, None, None)
        assert row["last_error"] == "fast path undecided for over three hours"
        assert row["next_attempt_at"] == "2100-01-01T00:05:00Z"

    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": expected_charge}
    row["next_attempt_at"] = due
    drained = settle_outbox_drain.drain_settle_outbox(10)
    assert drained["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert drained["recovered_micro"] == expected_charge
    row = database.settle_outbox[(auth_id, "settle")]
    assert row["status"] == "done" and row["settle_body"] is None
    auth = store.get_gateway_authorization(auth_id)
    assert auth is not None and auth.settled is True
    assert auth.finalized_cost_microdollars == expected_charge


def test_a_leased_intent_is_asked_with_the_charge_it_has_once_claimed(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two drains read one intent. One finds no decision and puts it back, a later
    delivery corrects the charge, and then the other claims what it read before. The
    first terminal that a lease records decides the charge, so it must not be the old one."""
    from trusted_router.services import settle_outbox_drain
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = authorized["authorization_id"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    row = database.settle_outbox[(auth_id, "settle")]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    corrected = int(row["actual_cost_micro"]) - 1
    assert corrected > 0
    claim = SpannerSettleOutbox._claim_one

    def corrected_before_it(outbox: Any, candidate: Any, **kwargs: Any) -> bool:
        database.settle_outbox[(auth_id, "settle")]["actual_cost_micro"] = corrected
        return claim(outbox, candidate, **kwargs)

    asked = len(door.seen)
    with monkeypatch.context() as late:
        late.setattr(SpannerSettleOutbox, "_claim_one", corrected_before_it)
        assert settle_outbox_drain.drain_settle_outbox(10)["outcomes"] == {"candidate_superseded": 1}
    assert len(door.seen) == asked
    row = database.settle_outbox[(auth_id, "settle")]
    assert (row["status"], row["attempts"], row["lease_owner"]) == ("pending", 0, None)

    # The next drain can have it at once.
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": corrected}
    settle_outbox_drain.drain_settle_outbox(10)
    assert door.seen[-1][1]["Charge"] == corrected
    auth = store.get_gateway_authorization(auth_id)
    assert auth is not None and auth.finalized_cost_microdollars == corrected


def test_a_lease_is_not_asked_for_an_intent_that_another_drain_has_claimed(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.services import settle_outbox_drain
    from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

    _store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = authorized["authorization_id"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    database.settle_outbox[(auth_id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    claim = SpannerSettleOutbox._claim_one

    def claimed_after_it(outbox: Any, candidate: Any, **kwargs: Any) -> bool:
        won = claim(outbox, candidate, **kwargs)
        database.settle_outbox[(auth_id, "settle")]["lease_owner"] = "another"
        return won

    monkeypatch.setattr(SpannerSettleOutbox, "_claim_one", claimed_after_it)
    asked = len(door.seen)
    assert settle_outbox_drain.drain_settle_outbox(10)["outcomes"] == {"candidate_superseded": 1}
    assert len(door.seen) == asked
    assert database.settle_outbox[(auth_id, "settle")]["lease_owner"] == "another"


@pytest.mark.parametrize("created", [None, "1970-01-01T00:00:00Z", "1969-12-31T00:00:00Z"])
def test_an_undecided_intent_with_no_creation_time_spends_its_attempts(
    door: _Door, monkeypatch: pytest.MonkeyPatch, created: str | None,
) -> None:
    """The overdue alert goes by a row's age and cannot report one that has none, so
    such a row is not kept waiting: its eighth try makes it dead, which is told of."""
    from trusted_router.services import settle_outbox_drain

    _store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = authorized["authorization_id"]
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
    row = database.settle_outbox[(auth_id, "settle")]
    row["created_at"] = created
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda _text, **kw: alerts.append(kw["fingerprint"]))

    for tried in range(1, 9):
        assert alerts == []
        row["next_attempt_at"] = "2020-01-01T00:00:00Z"
        settle_outbox_drain.drain_settle_outbox(10)
        row = database.settle_outbox[(auth_id, "settle")]
        assert (row["status"], row["attempts"]) == ("dead" if tried == 8 else "pending", tried)
    assert len(alerts) == 1


def test_a_failed_insert_after_admission_gives_the_hold_back(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """An insert that failed for certain (the store raised something other
    than an unknown outcome): the hold goes back at once."""
    from trusted_router import storage_gcp

    store, _database, key = _seed()

    def failing(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the insert was refused")

    monkeypatch.setattr(storage_gcp.SpannerStore, "_authorize_gateway_leased", failing)
    with pytest.raises(RuntimeError):
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "sealed-pilot"
    assert _refund_boot(door.seen[1][1]) == b"boot-pilot"


def test_an_insert_whose_outcome_is_unknown_keeps_the_hold_and_answers_503(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import storage_gcp
    from trusted_router.storage_errors import LeasedOutcomeUnknown

    store, _database, key = _seed()

    def unknown(*_args: Any, **kwargs: Any) -> None:
        raise LeasedOutcomeUnknown(kwargs["authorization_id"])

    monkeypatch.setattr(storage_gcp.SpannerStore, "_authorize_gateway_leased", unknown)
    with pytest.raises(Exception) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert getattr(caught.value, "status_code", None) == 503
    # The hold is kept for the row that may have landed: no refund is sent.
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


def test_a_byok_terminal_charges_the_lease_nothing(door: _Door) -> None:
    """A key's own provider paid: today's path books no credit usage for a
    BYOK terminal, and the lease is told nothing either."""
    store, _database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(authorized["authorization_id"])
    assert authorization is not None
    intent = SettleOutboxRow(
        authorization_id=authorization.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=306,
        selected_usage_type="BYOK",
    )
    gateway._settle_leased_authorization(
        authorization, settings=_pilot(), success=True, actual_cost=306, selected_usage_type="BYOK",
        generation=None, refund_benchmark=None, settle_intent=intent, typed_store=gateway.typed_billing_store(store),
        background_tasks=None, customer_billing_event=True, generation_model_id=MODEL, generation_provider="anthropic",
    )
    path, sent = door.seen[1]
    assert path == "/v1/settle" and sent["Charge"] == 0
    assert json.loads(base64.b64decode(sent["Money"]))["charge"] == 0


def test_a_route_with_a_byok_candidate_stays_on_todays_path(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS, ModelEndpoint

    store, database, key = _seed()
    for endpoint_id, endpoint in tuple(MODEL_ENDPOINTS.items()):
        if endpoint.model_id == MODEL:
            monkeypatch.delitem(MODEL_ENDPOINTS, endpoint_id)
    for usage_type, suffix in (("Credits", "prepaid"), ("BYOK", "byok")):
        endpoint = ModelEndpoint(
            id=f"{MODEL}@anthropic/{suffix}", model_id=MODEL, provider="anthropic", usage_type=usage_type,
            upstream_id="claude-haiku-4-5-20251001", supported_parameters=("max_tokens",),
            prompt_price_microdollars_per_million_tokens=1_000_000,
            completion_price_microdollars_per_million_tokens=5_000_000,
        )
        monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)
    store.upsert_byok_provider(workspace_id=WORKSPACE, provider="anthropic", secret_ref="ref-1", key_hint=None)  # noqa: S106 - a reference, not a secret
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert {e.rsplit("@", 1)[-1] for e in authorization.candidate_endpoint_ids} >= {"anthropic/byok"}
    assert _credit(database)["reserved"] > 0
    assert door.seen == []


def test_a_control_plane_without_the_settle_outbox_stays_on_todays_path(door: _Door) -> None:
    store, database, key = _seed()
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(settle_outbox_enabled=False))["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert _credit(database)["reserved"] > 0
    assert door.seen == []


def test_a_hold_not_given_back_after_a_failed_insert_is_an_error(
    door: _Door, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router import storage_gcp

    _store, _database, key = _seed()
    door.answers["/v1/refund"] = {"Status": "invalid"}

    def failing(*_args: Any, **_kwargs: Any) -> None:
        raise DeadlineExceeded("spanner")

    monkeypatch.setattr(storage_gcp.SpannerStore, "_authorize_gateway_leased", failing)
    with pytest.raises(DeadlineExceeded), caplog.at_level("ERROR", logger="trusted_router.routes.internal.gateway"):
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert any("NOT released" in record.getMessage() for record in caplog.records)


def test_a_key_with_an_alert_only_window_stays_on_todays_path(door: _Door) -> None:
    store, database, _key = _seed()
    _raw, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="alert-window", creator_user_id="user-pilot",
        limit_daily_microdollars=1_000, budget_alert_only=True,
    )
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert _credit(database)["reserved"] > 0
    assert door.seen == []


@pytest.mark.parametrize(("mode", "alert_only", "leased"), [
    ("off", True, False),
    ("off", False, False),
    ("alert", True, True),
    ("alert", False, False),
    ("enforce", True, True),
    ("enforce", False, True),
])
def test_fastpath_pilot_key_windows_admits_the_windowed_keys_it_covers(
    door: _Door, mode: str, alert_only: bool, leased: bool,
) -> None:
    """e2-key-windows section 5 at the route: the setting decides which
    windowed keys the pilot leases. A window far above the estimate, so an
    enforcing key's window check passes on the leased path too."""
    store, database, _key = _seed()
    _raw, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="windowed", creator_user_id="user-pilot",
        limit_daily_microdollars=10_000_000, budget_alert_only=alert_only,
    )
    settings = _pilot(fastpath_pilot_key_windows=mode)
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None
    if leased:
        assert authorization.fastpath_envelope == "sealed-pilot"
        assert [path for path, _sent in door.seen] == ["/v1/authorize"]
        assert _credit(database)["reserved"] == 0
    else:
        assert authorization.fastpath_envelope is None
        assert door.seen == []
        assert _credit(database)["reserved"] > 0


@pytest.mark.parametrize("mode", ["off", "alert", "enforce"])
def test_a_lifetime_cap_stays_on_todays_path_in_every_mode(door: _Door, mode: str) -> None:
    store, database, _key = _seed()
    _raw, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="capped-windowed", creator_user_id="user-pilot",
        limit_microdollars=10_000_000, limit_daily_microdollars=10_000_000, budget_alert_only=True,
    )
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(fastpath_pilot_key_windows=mode))["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert door.seen == []
    assert _credit(database)["reserved"] > 0


def test_a_store_without_the_activity_outbox_stays_on_todays_path(door: _Door) -> None:
    store, database = make_fake_store(request_record_write_mode="typed", operational_analytics_outbox_enabled=False)
    workspace = Workspace(id=WORKSPACE, name="Pilot", owner_user_id="user-pilot")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id, "shard": 0, "total_credits": 50_000_000, "total_usage": 0, "reserved": 0,
        "source_updated_at": None, "updated_at": None,
    }
    _raw, key = store.api_keys.create(workspace_id=workspace.id, name="k", creator_user_id="user-pilot")
    configure_store(store)
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    authorization = store.get_gateway_authorization(data["authorization_id"])
    assert authorization is not None and authorization.fastpath_envelope is None
    assert door.seen == []


def _lease_capped_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit keys with a cap or window, as e2-key-windows increment 1 will:
    today's cohort keeps them out (`key_capped`), so these tests lift only
    that one condition to reach the leased branches a capped key takes."""
    real = fd.pilot_reason
    monkeypatch.setattr(fd, "pilot_reason", lambda **kwargs: real(**{**kwargs, "key_capped": False}))


def test_a_window_rejection_after_admission_gives_the_hold_back(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 for an enforcing window comes after the front door admitted the
    request: no authorization row exists, so the hold goes back at once, not
    at the lease's end of life."""
    _lease_capped_keys(monkeypatch)
    store, database, _key = _seed()
    _raw, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="daily-window", creator_user_id="user-pilot", limit_daily_microdollars=1,
    )
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 429
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "sealed-pilot"
    assert _credit(database)["reserved"] == 0


def test_a_lifetime_cap_rejection_after_admission_gives_the_hold_back(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lifetime-cap precheck's 402 also comes after the admission: the
    hold goes back at once."""
    _lease_capped_keys(monkeypatch)
    store, database, _key = _seed()
    _raw, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="capped", creator_user_id="user-pilot", limit_microdollars=1_000,
    )
    database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] = 1_000
    store._lifetime_cap_exhausted_keys.add(key.hash)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 402
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "sealed-pilot"
    assert _credit(database)["reserved"] == 0


class _Outbox:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    def send(self, message: Any) -> None:
        self.sent.append(message)


def test_a_leased_settle_crossing_an_alert_only_window_emails_the_owner_once(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leased settle books the key's window usage, so an alert-only key's
    crossing is emailed as today's settle emails it, and only once."""
    _lease_capped_keys(monkeypatch)
    outbox = _Outbox()
    monkeypatch.setattr("trusted_router.services.budget_alerts.get_email_service", lambda _settings: outbox)
    store, _database, _key = _seed()
    owner = store.ensure_user("pilot-owner@example.com")
    store._write_entity("workspace", WORKSPACE, Workspace(id=WORKSPACE, name="Pilot", owner_user_id=owner.id))
    _raw, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="alert-window", creator_user_id=owner.id,
        limit_daily_microdollars=1, budget_alert_only=True,
    )
    for _ in range(2):
        authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
        authorization = store.get_gateway_authorization(authorized["authorization_id"])
        assert authorization is not None and authorization.fastpath_envelope == "sealed-pilot"
        data = gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())["data"]
        assert data["settled"] is True
    assert len(outbox.sent) == 1
    assert outbox.sent[0].to == "pilot-owner@example.com" and "daily" in outbox.sent[0].subject


def test_a_leased_settle_claims_the_acquisition_milestones(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful leased settle records the successful API call, as
    today's settle does; a refund does not."""
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        gateway,
        "record_successful_api_call_safely",
        lambda workspace_id, *, model, provider: calls.append((workspace_id, model, provider)),
    )
    _store, _database, key = _seed()
    refunded = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    gateway._settle_gateway_authorization(_settle_body(refunded, success=False), success=False, settings=_pilot())
    assert calls == []
    settled = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    gateway._settle_gateway_authorization(_settle_body(settled), success=True, settings=_pilot())
    assert calls == [(WORKSPACE, MODEL, "anthropic")]


def _auth_id_for(*, held_back_step17: bool, skip: int = 0) -> str:
    from trusted_router.services.fastpath_shares import STEP_NOT_STREAMING, held_back

    seen = 0
    for i in range(1, 2_000):
        candidate = f"gwa-{i:032x}"
        if held_back(candidate, STEP_NOT_STREAMING) is held_back_step17:
            if seen == skip:
                return candidate
            seen += 1
    raise AssertionError("no matching authorization id")


def _without_per_request_fields(data: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in data.items()
        if k not in {"timing", "authorization_id", "generation_id", "credit_reservation_id", "idempotency_key"}
    }


def _not_streaming_pilot(**overrides: Any) -> Settings:
    options: dict[str, Any] = {
        "stage_d_eligibility_enabled": True,
        "stage_d_pilot_workspace_ids": WORKSPACE,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_settle_followups": True,
        "fastpath_settle_mark_percent": 100,
    }
    options.update(overrides)
    return _pilot(**options)


LEASE_ID = "A" * 22
ADMIT_WITH_LEASE = {**ADMIT, "Lease": LEASE_ID}


def _seed_with_lease() -> tuple[Any, Any, Any]:
    store, database, key = _seed()
    database.fastpath_leases[LEASE_ID] = {
        "workspace_id": WORKSPACE, "state": "open", "retire_at": None, "admit_floor": None,
    }
    return store, database, key


@pytest.mark.parametrize("route_type", ["chat.completions", "messages", "embeddings", "decide"])
@pytest.mark.parametrize("repriced", [False, True])
def test_a_leased_request_that_froze_no_prices_settles_on_a_route_withdrawn_since(
    door: _Door, monkeypatch: pytest.MonkeyPatch, route_type: str, repriced: bool,
) -> None:
    """A release that no longer sells the route settles what a lease admitted on it,
    at the price that the request was sold at. At another it leaves it to be tried again."""
    store, database, key = _seed()
    before, prior = (
        gateway._authorize_gateway_sync(_request(), _body(key.hash, route_type=route_type), _pilot())["data"] for _ in range(2))
    unused = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"]
    gateway._settle_gateway_authorization(_settle_body(before), success=True, settings=_pilot())
    path, sent = door.seen[-1]
    assert path == "/v1/settle" and sent["Charge"] > 0
    booked = store.get_gateway_authorization(before["authorization_id"]).finalized_cost_microdollars
    assert booked > 0
    row = store.get_gateway_authorization(prior["authorization_id"])
    assert row is not None and row.fastpath_envelope == "sealed-pilot" and row.pricing_snapshot is None and row.lease_mark is None

    route = MODEL_ENDPOINTS[prior["endpoint_id"]]
    known = dataclasses.replace(
        route, completion_price_microdollars_per_million_tokens=route.completion_price_microdollars_per_million_tokens + 1,
    ) if repriced else route
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {route.id: (MODELS[route.model_id], known)})
    monkeypatch.delitem(MODEL_ENDPOINTS, route.id)
    asked, usage = len(door.seen), dict(database.typed[KEY_LIMIT_TABLE][(key.hash, 0)])
    settle = _settle_body(prior)
    if repriced:
        with pytest.raises(HTTPException) as refused:
            gateway._settle_gateway_authorization(settle, success=True, settings=_pilot())
        assert refused.value.status_code == 503 and len(door.seen) == asked
        assert not store.get_gateway_authorization(prior["authorization_id"]).settled
        assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)] == usage
        return
    gateway._settle_gateway_authorization(settle, success=True, settings=_pilot())
    assert door.seen[asked][0] == "/v1/settle" and door.seen[asked][1]["Charge"] == sent["Charge"]
    settled = store.get_gateway_authorization(prior["authorization_id"])
    assert settled.settled and settled.finalized_cost_microdollars == booked
    assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] - usage["usage"] == usage["usage"] - unused > 0


@pytest.mark.parametrize("route_type", ["chat.completions", "responses"])
def test_not_streaming_freezes_prices_on_leased_row_without_changing_answer(
    door: _Door, monkeypatch: pytest.MonkeyPatch, route_type: str,
) -> None:
    """Step 17: a leased non-streaming chat or responses request freezes its
    prices on the row and marks it settle, while the authorize response stays
    byte-for-byte identical to today's (excluding timing and fresh ids)."""
    from trusted_router.stage_d import NOT_STREAMING_SNAPSHOT_REASON, parse_pricing_snapshot

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    off = _not_streaming_pilot(fastpath_not_streaming_percent=0)
    on = _not_streaming_pilot(fastpath_not_streaming_percent=100)

    baseline = gateway._authorize_gateway_sync(_request(), _body(key.hash, route_type=route_type), off)["data"]
    baseline_row = store.get_gateway_authorization(baseline["authorization_id"])
    assert baseline_row is not None
    assert baseline_row.pricing_snapshot is None
    # What it did not freeze is told by a fingerprint, as a node's own row tells it.
    assert baseline_row.fastpath_envelope == "sealed-pilot"
    assert baseline_row.candidate_tariffs == tariffs(
        effective_endpoint(MODEL_ENDPOINTS[each], at=baseline_row.created_at) for each in baseline_row.candidate_endpoint_ids)
    assert baseline_row.heartbeat_seq is None
    assert baseline_row.stage_d_reason == "not_streaming"
    assert baseline_row.lease_mark is None

    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for(held_back_step17=False))
    frozen = gateway._authorize_gateway_sync(_request(), _body(key.hash, route_type=route_type), on)["data"]
    assert _without_per_request_fields(frozen) == _without_per_request_fields(baseline)
    assert frozen["stage_d"] == {"eligible": False, "reason": "not_streaming"}
    assert frozen["candidate_cost_reporting"] is False
    assert "candidate_prices" not in frozen and "cap_micro" not in frozen

    row = store.get_gateway_authorization(frozen["authorization_id"])
    assert row is not None
    assert row.fastpath_envelope == "sealed-pilot"
    assert row.stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
    assert row.pricing_snapshot is not None
    assert parse_pricing_snapshot(row.pricing_snapshot)["candidates"]
    assert row.candidate_tariffs is None
    assert row.heartbeat_seq == 0
    assert row.lease_mark == "settle"


def test_not_streaming_freezes_the_price_of_the_admissions_own_moment(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A price can depend on the hour or on a date: the row keeps the one of
    the admission's time, not the catalog's plain one."""
    from trusted_router.stage_d import parse_pricing_snapshot

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    asked: dict[Any, int] = {}
    plain = gateway.effective_endpoint

    def of_the_hour(endpoint: Any, *, at: Any) -> Any:
        priced = plain(endpoint, at=at)
        price = priced.prompt_price_microdollars_per_million_tokens + 123_000
        asked[at] = price
        return dataclasses.replace(priced, prompt_price_microdollars_per_million_tokens=price)

    monkeypatch.setattr(gateway, "effective_endpoint", of_the_hour)
    data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash), _not_streaming_pilot(fastpath_not_streaming_percent=100),
    )["data"]
    row = store.get_gateway_authorization(data["authorization_id"])
    assert row is not None and row.pricing_snapshot is not None
    (candidate,) = parse_pricing_snapshot(row.pricing_snapshot)["candidates"]
    ((at, price),) = asked.items()
    assert candidate["rates"]["input_micro_per_million"] == price
    assert dt.datetime.fromisoformat(row.created_at.replace("Z", "+00:00")) == at


def test_not_streaming_preserves_stage_d_disabled_answer_and_still_freezes_row(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage D's own switches govern the answer's reason (stage_d_disabled),
    not whether step 17 freezes and marks the leased row."""
    from trusted_router.stage_d import NOT_STREAMING_SNAPSHOT_REASON

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    settings = _not_streaming_pilot(
        stage_d_eligibility_enabled=False,
        fastpath_not_streaming_percent=100,
    )
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for(held_back_step17=False))
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)["data"]
    assert data["stage_d"] == {"eligible": False, "reason": "stage_d_disabled"}
    assert data["candidate_cost_reporting"] is False
    row = store.get_gateway_authorization(data["authorization_id"])
    assert row is not None
    assert row.stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
    assert row.pricing_snapshot is not None
    assert row.heartbeat_seq == 0
    assert row.lease_mark == "settle"


def test_not_streaming_held_back_at_step17_freezes_row_without_mark(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hundredth at step 17 freezes its prices and takes the new reason,
    but gets no lease_mark."""
    from trusted_router.stage_d import NOT_STREAMING_SNAPSHOT_REASON

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    settings = _not_streaming_pilot(fastpath_not_streaming_percent=100)
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for(held_back_step17=True))
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)["data"]
    row = store.get_gateway_authorization(data["authorization_id"])
    assert row is not None
    assert row.stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
    assert row.pricing_snapshot is not None
    assert row.heartbeat_seq == 0
    assert row.lease_mark is None


@pytest.mark.parametrize("percent", [100, 0])
def test_a_leased_request_that_does_not_stream_settles_on_a_fallback_held_since(
    door: _Door, monkeypatch: pytest.MonkeyPatch, percent: int,
) -> None:
    """No heartbeat says which route served it, so its settle's own name does,
    at the price of its admission. Without the frozen prices it is asked again."""
    from tests.fixture_routes import serve_on_fixture_route
    from trusted_router import catalog, catalog_registry

    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", {})
    monkeypatch.setattr(catalog_registry, "HELD_CHAT_SETTLEMENT_ROUTES", {})
    first = serve_on_fixture_route(monkeypatch, "fixture/first", "mistral", author="mistral")
    fallback = serve_on_fixture_route(
        monkeypatch, "fixture/second", "lyceum", author="mistral",
        prompt_price_microdollars_per_million_tokens=50_000_000,
        completion_price_microdollars_per_million_tokens=70_000_000,
    )
    store, database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    settings = _not_streaming_pilot(fastpath_not_streaming_percent=percent)
    ids = iter(_auth_id_for(held_back_step17=True, skip=skip) for skip in range(3))
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: next(ids))
    authorized = [
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, model=first.model_id, models=[first.model_id, fallback.model_id]), settings,
        )["data"] for _ in range(3)
    ]

    def settle(which: int, endpoint: Any, charge: int) -> None:
        body = _settle_body(authorized[which]).model_copy(update={
            "selected_endpoint": endpoint.id, "selected_model": endpoint.model_id})
        assert body.streamed is False
        door.answers["/v1/settle"] = {**WON, "Charge": charge}
        data = gateway._settle_gateway_authorization(body, success=True, settings=settings)["data"]
        path, sent = door.seen[-1]
        row = store.get_gateway_authorization(authorized[which]["authorization_id"])
        assert path == "/v1/settle" and row.settled
        assert (data["model"], data["provider"]) == (endpoint.model_id, endpoint.provider)
        assert sent["Charge"] == data["cost_microdollars"] == row.finalized_cost_microdollars == charge
        assert json.loads(json.loads(base64.b64decode(sent["Full"]))["generation"]["payload"])["streamed"] is False

    held = store.get_gateway_authorization(authorized[2]["authorization_id"])
    assert held.endpoint_id == first.id and held.candidate_endpoint_ids == [first.id, fallback.id]
    assert held.fastpath_envelope and held.lease_mark is None and held.selected_endpoint_id is None
    assert (held.pricing_snapshot is not None) is (percent == 100)
    # What each route charges while the catalog has it.
    settle(0, fallback, 90 * 50 + 40 * 70)
    settle(1, first, 90 * 1 + 40 * 3)

    monkeypatch.setitem(catalog_registry.HELD_CHAT_SETTLEMENT_ROUTES, fallback.id, (
        catalog.MODELS[fallback.model_id],
        dataclasses.replace(fallback, prompt_price_microdollars_per_million_tokens=90_000_000),
    ))
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, fallback.id)
    if percent == 100:
        settle(2, fallback, 90 * 50 + 40 * 70)
        return
    asked = len(door.seen)
    with pytest.raises(HTTPException) as refused:
        settle(2, fallback, 90 * 50 + 40 * 70)
    assert refused.value.status_code == 503 and len(door.seen) == asked
    assert store.get_gateway_authorization(held.id).settled is False


def test_not_streaming_unleased_request_stays_unfrozen(door: _Door) -> None:
    """When the front door does not lease the request, or a strict key is not
    leased by Python, the row stays unfrozen."""
    store, _database, key = _seed_with_lease()
    settings = _not_streaming_pilot(fastpath_not_streaming_percent=100)
    door.answers["/v1/authorize"] = {"Status": "off"}
    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)["data"]
    row = store.get_gateway_authorization(data["authorization_id"])
    assert row is not None
    assert row.fastpath_envelope is None
    assert row.pricing_snapshot is None
    assert row.heartbeat_seq is None
    assert row.stage_d_reason == "not_streaming"
    assert row.lease_mark is None

    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    _raw, strict_key = store.api_keys.create(
        workspace_id=WORKSPACE, name="strict-key", creator_user_id="user-pilot", budget_strict=True,
    )
    strict_data = gateway._authorize_gateway_sync(_request(), _body(strict_key.hash), settings)["data"]
    strict_row = store.get_gateway_authorization(strict_data["authorization_id"])
    assert strict_row is not None
    assert strict_row.fastpath_envelope is None
    assert strict_row.pricing_snapshot is None
    assert strict_row.heartbeat_seq is None
    assert strict_row.stage_d_reason == "stage_d_disabled"
    assert strict_row.lease_mark is None


def test_not_streaming_exclusions_stay_unfrozen_or_keep_own_snapshot(
    door: _Door, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Requests excluded by section 2 stay unfrozen (uncovered workspace,
    messages route, receipt fee, Abliterate's estimated usage beside another
    model) or keep their own frozen snapshot and reason (Abliterate alone)."""
    from tests.pinned_manifests import serve_committed_route
    from trusted_router.services.fastpath_shares import STEP_NOT_STREAMING, share
    from trusted_router.stage_d import ESTIMATED_USAGE_SNAPSHOT_REASON

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    ids = iter(_auth_id_for(held_back_step17=False, skip=i) for i in range(10))
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: next(ids))

    # Uncovered workspace (percent at exact share leaves it out).
    edge_percent = share(WORKSPACE, STEP_NOT_STREAMING)
    uncovered = _not_streaming_pilot(fastpath_not_streaming_percent=edge_percent)
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(_request(), _body(key.hash), uncovered)["data"]["authorization_id"]
    )
    assert row is not None and row.fastpath_envelope == "sealed-pilot"
    assert row.pricing_snapshot is None and row.stage_d_reason == "not_streaming" and row.lease_mark is None

    covered = _not_streaming_pilot(fastpath_not_streaming_percent=100)
    # Non-covered route (messages).
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(_request(), _body(key.hash, route_type="messages"), covered)["data"]["authorization_id"]
    )
    assert row is not None and row.fastpath_envelope == "sealed-pilot"
    assert row.pricing_snapshot is None and row.stage_d_reason == "not_streaming" and row.lease_mark is None

    # Receipt fee excluded.
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(_request(), _body(key.hash, inference_receipt=True), covered)["data"]["authorization_id"]
    )
    assert row is not None and row.fastpath_envelope == "sealed-pilot"
    assert row.pricing_snapshot is None and row.stage_d_reason == "not_streaming" and row.lease_mark is None

    # Abliterate's committed route, whether or not the hourly refresh has it down this hour.
    estimated = "abliterate/abliterate-0.3-fast"
    serve_committed_route(monkeypatch, tmp_path, f"{estimated}@abliterate/prepaid")
    # Its estimated usage beside another model's counted one, in either order.
    for models in ([estimated, MODEL], [MODEL, estimated]):
        row = store.get_gateway_authorization(gateway._authorize_gateway_sync(
            _request(), _body(key.hash, model=models[0], models=models), covered)["data"]["authorization_id"])
        assert row is not None and row.fastpath_envelope == "sealed-pilot"
        assert row.model_id == models[0] and set(row.candidate_model_ids) == set(models)
        assert row.pricing_snapshot is None and row.stage_d_reason == "not_streaming" and row.lease_mark is None

    # Abliterate estimated usage alone keeps its own frozen prices and reason.
    abliterate_data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, model=estimated), covered,
    )["data"]
    abliterate_row = store.get_gateway_authorization(abliterate_data["authorization_id"])
    assert abliterate_row is not None and abliterate_row.fastpath_envelope == "sealed-pilot"
    assert abliterate_row.stage_d_reason == ESTIMATED_USAGE_SNAPSHOT_REASON
    assert abliterate_row.pricing_snapshot is not None
    assert abliterate_row.lease_mark is None


def test_not_streaming_snapshot_is_computed_before_fastpath_admission(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing that can raise comes between _fastpath_admission and the write:
    a failure computing the frozen snapshot raises before the front door is
    asked for a lease."""
    store, _database, key = _seed()
    settings = _not_streaming_pilot(fastpath_not_streaming_percent=100)

    def _boom(_doc: Any) -> str:
        raise RuntimeError("snapshot boom")

    monkeypatch.setattr(gateway, "canonical_pricing_snapshot", _boom)
    with pytest.raises(RuntimeError, match="snapshot boom"):
        gateway._authorize_gateway_sync(_request(), _body(key.hash), settings)
    assert door.seen == []


def _auth_id_for_step15(*, held_back_step15: bool, skip: int = 0) -> str:
    from trusted_router.services.fastpath_shares import STEP_MESSAGES, held_back

    seen = 0
    for i in range(1, 2_000):
        candidate = f"gwa-{i:032x}"
        if held_back(candidate, STEP_MESSAGES) is held_back_step15:
            if seen == skip:
                return candidate
            seen += 1
    raise AssertionError("no matching authorization id")


def _messages_pilot(**overrides: Any) -> Settings:
    options: dict[str, Any] = {
        "stage_d_eligibility_enabled": True,
        "stage_d_pilot_workspace_ids": WORKSPACE,
        "fastpath_pilot_streams": True,
        "fastpath_stream_ceiling": True,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_settle_followups": True,
        "fastpath_settle_mark_percent": 100,
    }
    options.update(overrides)
    return _pilot(**options)


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
def test_messages_stream_and_non_stream_off_and_on(
    door: _Door, monkeypatch: pytest.MonkeyPatch, stream: bool,
) -> None:
    """Step 15: with percent 0, a messages stream is not leased (reason route)
    and a non-stream stays unfrozen. With percent 100, both are leased with
    Stream=False and no Ceiling, get leased_messages + pricing_snapshot +
    heartbeat_seq=0 + lease_mark='settle' (never 'settle,hb'), and keep their
    existing authorize answer."""
    from trusted_router.stage_d import MESSAGES_SNAPSHOT_REASON, parse_pricing_snapshot

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    off = _messages_pilot(fastpath_messages_percent=0)
    on = _messages_pilot(
        fastpath_messages_percent=100,
        fastpath_heartbeat_fields=True,
        fastpath_heartbeat_rules=True,
        fastpath_marked_heartbeats=True,
        fastpath_heartbeat_mark_percent=100,
    )
    expected_answer_reason = "route" if stream else "not_streaming"

    # Percent 0: stream is passed over (not leased); non-stream is leased unfrozen.
    req_body = _body(key.hash, route_type="messages", stream=stream, max_output_tokens=16_384)
    baseline = gateway._authorize_gateway_sync(_request(), req_body, off)["data"]
    baseline_row = store.get_gateway_authorization(baseline["authorization_id"])
    assert baseline_row is not None
    assert baseline["stage_d"] == {"eligible": False, "reason": expected_answer_reason}
    assert baseline["candidate_cost_reporting"] is False
    assert "candidate_prices" not in baseline and "cap_micro" not in baseline
    assert baseline_row.pricing_snapshot is None
    assert baseline_row.heartbeat_seq is None
    assert baseline_row.stage_d_reason == expected_answer_reason
    assert baseline_row.lease_mark is None
    if stream:
        assert baseline_row.fastpath_envelope is None and door.seen == []
    else:
        assert baseline_row.fastpath_envelope == "sealed-pilot" and len(door.seen) == 1

    # Percent 100: both stream and non-stream are leased with Stream=False, Ceiling=0.
    door.seen.clear()
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for_step15(held_back_step15=False))
    frozen = gateway._authorize_gateway_sync(_request(), req_body, on)["data"]
    assert _without_per_request_fields(frozen) == _without_per_request_fields(baseline)
    assert frozen["stage_d"] == {"eligible": False, "reason": expected_answer_reason}
    assert frozen["candidate_cost_reporting"] is False
    assert "candidate_prices" not in frozen and "cap_micro" not in frozen
    assert len(door.seen) == 1
    path, sent = door.seen[0]
    assert path == "/v1/authorize"
    assert sent["Stream"] is False
    assert sent.get("Ceiling", 0) == 0

    row = store.get_gateway_authorization(frozen["authorization_id"])
    assert row is not None
    assert row.fastpath_envelope == "sealed-pilot"
    assert row.stage_d_reason == MESSAGES_SNAPSHOT_REASON
    assert row.pricing_snapshot is not None
    assert parse_pricing_snapshot(row.pricing_snapshot)["candidates"]
    assert row.heartbeat_seq == 0
    # Even with heartbeat marks at 100%, a messages row never gets settle,hb.
    assert row.lease_mark == "settle"

    # Step 15 hundredth: freezes prices with leased_messages, but gets no mark.
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for_step15(held_back_step15=True))
    held_data = gateway._authorize_gateway_sync(_request(), req_body, on)["data"]
    held_row = store.get_gateway_authorization(held_data["authorization_id"])
    assert held_row is not None
    assert held_row.stage_d_reason == MESSAGES_SNAPSHOT_REASON
    assert held_row.pricing_snapshot is not None
    assert held_row.heartbeat_seq == 0
    assert held_row.lease_mark is None

    # Front door declines (Status: off): row stays as today.
    door.answers["/v1/authorize"] = {"Status": "off"}
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for_step15(held_back_step15=False, skip=1))
    declined = gateway._authorize_gateway_sync(_request(), req_body, on)["data"]
    declined_row = store.get_gateway_authorization(declined["authorization_id"])
    assert declined_row is not None
    assert declined_row.fastpath_envelope is None
    assert declined_row.pricing_snapshot is None
    assert declined_row.heartbeat_seq is None
    assert declined_row.stage_d_reason == expected_answer_reason
    assert declined_row.lease_mark is None


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
def test_messages_exclusions_each_single_condition_refused(
    door: _Door, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stream: bool,
) -> None:
    """First proves the unchanged baseline is admitted with leased_messages,
    then changes one condition per refusal case and checks it stays out."""
    from tests.pinned_manifests import serve_committed_route
    from trusted_router.services.fastpath_shares import STEP_MESSAGES, share
    from trusted_router.stage_d import ESTIMATED_USAGE_SNAPSHOT_REASON, MESSAGES_SNAPSHOT_REASON
    from trusted_router.storage_models import OAuthApp

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    ids = iter(_auth_id_for_step15(held_back_step15=False, skip=i) for i in range(20))
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: next(ids))
    covered = _messages_pilot(fastpath_messages_percent=100)
    expected_unfrozen_reason = "route" if stream else "not_streaming"

    # Baseline: unchanged messages request IS admitted with leased_messages.
    base_row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, route_type="messages", stream=stream), covered,
        )["data"]["authorization_id"]
    )
    assert base_row is not None
    assert base_row.fastpath_envelope == "sealed-pilot"
    assert base_row.stage_d_reason == MESSAGES_SNAPSHOT_REASON
    assert base_row.pricing_snapshot is not None
    assert base_row.heartbeat_seq == 0
    assert base_row.lease_mark == "settle"

    # 1. Uncovered workspace (percent equal to workspace share).
    uncovered = _messages_pilot(fastpath_messages_percent=share(WORKSPACE, STEP_MESSAGES))
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, route_type="messages", stream=stream), uncovered,
        )["data"]["authorization_id"]
    )
    assert row is not None and row.pricing_snapshot is None and row.stage_d_reason == expected_unfrozen_reason
    assert row.lease_mark is None
    assert (row.fastpath_envelope is None) is stream

    # 2. Claude web search (additional_cost_reservation_microdollars > 0).
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, route_type="messages", stream=stream, additional_cost_reservation_microdollars=10_000),
            covered,
        )["data"]["authorization_id"]
    )
    assert row is not None and row.pricing_snapshot is None and row.stage_d_reason == expected_unfrozen_reason
    assert row.lease_mark is None

    # 3. Receipt fee (inference_receipt=True).
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, route_type="messages", stream=stream, inference_receipt=True), covered,
        )["data"]["authorization_id"]
    )
    assert row is not None and row.pricing_snapshot is None and row.stage_d_reason == expected_unfrozen_reason
    assert row.lease_mark is None

    # 4. App markup.
    markup_owner = store.ensure_user("pilot-markup@example.com")
    markup_owner.identity_status = "approved"
    markup_owner.identity_verified_name = "Pilot Owner"
    store._write_entity("user", markup_owner.id, markup_owner)
    markup_app = OAuthApp(
        id="app-markup-msg", owner_user_id=markup_owner.id, name="Markup App",
        redirect_uris=["https://app.example/cb"], markup_basis_points=500,
    )
    store.create_oauth_app(markup_app)
    _raw_markup, markup_key = store.api_keys.create(
        workspace_id=WORKSPACE, name="markup-key", creator_user_id=markup_owner.id, app_id=markup_app.id,
    )
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(), _body(markup_key.hash, route_type="messages", stream=stream), covered,
        )["data"]["authorization_id"]
    )
    assert row is not None and row.app_markup_basis_points == 500
    assert row.pricing_snapshot is None and row.stage_d_reason == expected_unfrozen_reason
    assert row.lease_mark is None

    # 5. Service tier (first show the same model without service_tier is admitted).
    priority_model = "openai/gpt-5.6-luna"
    tier_base = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, route_type="messages", stream=stream, model=priority_model), covered,
        )["data"]["authorization_id"]
    )
    assert tier_base is not None and tier_base.stage_d_reason == MESSAGES_SNAPSHOT_REASON
    assert tier_base.pricing_snapshot is not None and tier_base.lease_mark == "settle"
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, route_type="messages", stream=stream, model=priority_model, service_tier="priority"),
            covered,
        )["data"]["authorization_id"]
    )
    assert row is not None and row.fastpath_envelope is None
    assert row.pricing_snapshot is None and row.stage_d_reason == expected_unfrozen_reason
    assert row.lease_mark is None

    # 6. Abliterate estimated usage beside another model stays unfrozen; alone keeps its own reason.
    estimated = "abliterate/abliterate-0.3-fast"
    serve_committed_route(monkeypatch, tmp_path, f"{estimated}@abliterate/prepaid")
    row = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, route_type="messages", stream=stream, model=MODEL, models=[MODEL, estimated]),
            covered,
        )["data"]["authorization_id"]
    )
    assert row is not None and row.pricing_snapshot is None and row.stage_d_reason == expected_unfrozen_reason
    assert row.lease_mark is None

    alone = store.get_gateway_authorization(
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, route_type="messages", stream=stream, model=estimated), covered,
        )["data"]["authorization_id"]
    )
    assert alone is not None and alone.stage_d_reason == ESTIMATED_USAGE_SNAPSHOT_REASON and alone.lease_mark is None

    # 7. Non-messages route (chat.completions with step 17 off) is not frozen by step 15.
    if not stream:
        chat_row = store.get_gateway_authorization(
            gateway._authorize_gateway_sync(
                _request(), _body(key.hash, route_type="chat.completions", stream=False), covered,
            )["data"]["authorization_id"]
        )
        assert chat_row is not None and chat_row.pricing_snapshot is None and chat_row.stage_d_reason == "not_streaming"
        assert chat_row.lease_mark is None


@pytest.mark.parametrize("overlap", [False, True], ids=["off-the-overlap-list", "on-the-overlap-list"])
@pytest.mark.parametrize(("route_type", "stream", "mark"), [
    ("messages", False, "settle"), ("messages", True, "settle"), ("chat.completions", False, None)])
def test_a_ticket_for_a_leased_request_is_the_nodes_to_ask_for(
    door: _Door, monkeypatch: pytest.MonkeyPatch, route_type: str, stream: bool, mark: str | None, overlap: bool,
) -> None:
    """A request that Python leases itself, as the deployed settings have it, is
    answered with the frozen prices and no ticket, and settles on the older wire
    (async_settle_admits_request); a node that leases the same one asks for the
    ticket, which is of the same prices. The operator's overlap list alone has one
    from Python too. So it is of a messages request, streams and others, as of chat."""
    from tests.test_async_settle_ticket import runtime
    from trusted_router.routes.internal.fastpath_async_ticket import EdgeTicketRequest
    from trusted_router.services import async_settle

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    settings = _messages_pilot(
        fastpath_messages_percent=100, async_settle_enabled=True, async_settle_protection=True,
        fastpath_edge_async_ticket_workspaces="*", storage_backend="spanner-clickhouse",
        fastpath_pilot_all=True, fastpath_pilot_workspaces="",
        async_settle_fastpath_overlap_workspaces=WORKSPACE if overlap else "",
    )
    switch = fd.EnabledWorkspaceCopy(lambda: frozenset({WORKSPACE}), clock=lambda: 0.0)
    switch.refresh()
    monkeypatch.setattr(gateway, "_fastpath_switch", switch)
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for_step15(held_back_step15=False))
    request = Request({
        "type": "http", "method": "POST", "path": "/", "app": SimpleNamespace(state=SimpleNamespace(async_settle=runtime())),
        "headers": [(b"x-tr-boot-auth", b"kid=boot-pilot,sig=x"), (b"x-tr-settlement-mode", b"async-v1")]})
    body = _body(key.hash, route_type=route_type, stream=stream, invocation_nonce="nonce-of-this-one")
    answer = gateway._authorize_gateway_sync(request, body, settings)["data"]
    row = store.get_gateway_authorization(answer["authorization_id"])
    assert row is not None and (row.fastpath_envelope, row.lease_mark) == ("sealed-pilot", mark)
    assert answer["billing_snapshot"]["candidates"]
    assert answer["async_eligible"] is ("settlement_ticket" in answer) is overlap

    asked = EdgeTicketRequest.model_validate({
        "v": 1, "authorization_id": row.id, "workspace_id": row.workspace_id, "key_hash": row.key_hash,
        "reservation_id": row.credit_reservation_id, "invocation_nonce": row.invocation_nonce, "route_type": route_type,
        "streamed": stream, "region": row.region, "candidate_endpoint_ids": row.candidate_endpoint_ids,
        "priced_at": int(dt.datetime.fromisoformat(row.created_at.replace("Z", "+00:00")).timestamp()),
        "billing_snapshot_hash": answer["billing_snapshot_hash"]})
    issued = async_settle.edge_ticket(body=asked, settings=settings, runtime=runtime(), typed=True, now=asked.priced_at)
    assert issued["async_eligible"] is True
    [claims] = [json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
                for part in issued["settlement_ticket"].split(".")[1:2]]
    assert (claims["authorization_id"], claims["route_type"], claims["streamed"], claims["snapshot_hash"]) == (
        row.id, route_type, stream, answer["billing_snapshot_hash"])


def test_messages_stream_settle_records_streamed_true_on_older_wire(
    door: _Door, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leased messages stream is admitted with Stream=False, and its settle
    on the older wire records streamed=True in generation, activity, and benchmark."""
    from trusted_router.stage_d import MESSAGES_SNAPSHOT_REASON

    store, _database, key = _seed_with_lease()
    door.answers["/v1/authorize"] = ADMIT_WITH_LEASE
    settings = _messages_pilot(fastpath_messages_percent=100)
    monkeypatch.setattr(gateway, "_new_gateway_authorization_id", lambda: _auth_id_for_step15(held_back_step15=True))

    authorized = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, route_type="messages", stream=True), settings,
    )["data"]
    row = store.get_gateway_authorization(authorized["authorization_id"])
    assert row is not None and row.stage_d_reason == MESSAGES_SNAPSHOT_REASON and row.lease_mark is None
    assert door.seen[-1][1]["Stream"] is False

    sent_body = _settle_body(authorized)
    settle_body = type(sent_body).model_validate({**sent_body.model_dump(exclude_unset=True), "route_type": "messages", "streamed": True})
    door.answers["/v1/settle"] = {**WON, "Charge": 200}
    data = gateway._settle_gateway_authorization(settle_body, success=True, settings=settings)["data"]
    assert data["settled"] is True
    path, sent = door.seen[-1]
    assert path == "/v1/settle"
    record = json.loads(base64.b64decode(sent["Full"]))
    assert json.loads(record["authorization"]["payload"])["stage_d_reason"] == MESSAGES_SNAPSHOT_REASON
    assert json.loads(record["generation"]["payload"])["route_type"] == "messages"
    assert json.loads(record["generation"]["payload"])["streamed"] is True
    assert json.loads(record["activity"]["payload"])["streamed"] is True
    assert json.loads(record["benchmark"]["payload"])["route_type"] == "messages"
    assert json.loads(record["benchmark"]["payload"])["streamed"] is True

