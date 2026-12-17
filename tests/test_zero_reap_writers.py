"""Zero-reap writers, heartbeat snapshot reaps, undecided answers and _read_reap.

Every zero-reap mark in this module comes from production code (never written
directly into the fake store). Reuses fixtures from
tests/test_zero_reap_settle_readers.py and tests/test_fastpath_streams_terminals.py.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from google.api_core.exceptions import DeadlineExceeded

from tests.drain_pass_clock import pin_every_drain
from tests.fakes.spanner import _FakeTransaction, _ParamTypes
from tests.test_async_settle_handler import _drain_async, call
from tests.test_fastpath_pilot_route import (
    MODEL,
    WORKSPACE,
    _body,
    _credit,
    _pilot,
    _request,
    _seed,
    _settle_body,
)
from tests.test_fastpath_streams_cohort import _declared_boot
from tests.test_fastpath_streams_terminals import (
    ZERO_REAP,
    _expire,
    _Fleet,
    _leased_stream,
    _reaped,
    fleet,  # noqa: F401 - pytest fixture
)
from tests.test_zero_reap_settle_readers import (
    FIXED_ISO,
    FIXED_NOW,
    _activities,
    _assert_recorded_tokens,
    _benchmarks,
    _Env,
    _generations,
    _key_usage_snapshot,
    _older_outbox_row,
    _setup_env,
)
from trusted_router import storage_gcp, storage_gcp_settle_outbox
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayHeartbeatRequest, GatewaySettleRequest
from trusted_router.services import (
    fastpath_frontdoor as fd,
)
from trusted_router.services import (
    fastpath_settle,
    settle_outbox_apply,
    settle_outbox_drain,
)
from trusted_router.stage_d import parse_pricing_snapshot
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_gcp_stage_d import (
    delivered_usage_charge_microdollars,
    normalized_delivered_prompt,
)
from trusted_router.storage_models import (
    ProviderBenchmarkSample,
    SettleOutboxRow,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType

ALT_ENDPOINT = "alt-vendor/alt-model@alt-provider/secondary"
HB_COUNTS_ZERO_REAP = {
    "input_tokens": 150,
    "output_tokens": 80,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 0,
}
HB_COUNTS_1 = {
    "input_tokens": 110,
    "output_tokens": 20,
    "cache_read_input_tokens": 5,
    "cache_creation_input_tokens": 0,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 7,
}
HB_COUNTS_2 = {
    "input_tokens": 180,
    "output_tokens": 60,
    "cache_read_input_tokens": 15,
    "cache_creation_input_tokens": 0,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 19,
}
HB_STARTED_AT_MS = 1797076800000
HB_ACCEPT = (200, {"Status": "accepted", "Deadline": "2099-01-01T00:05:00Z"})
HB_FAIL = (502, {"error": "owner unavailable"})


@pytest.fixture(autouse=True)
def _reset_store() -> Any:
    try:
        yield
    finally:
        configure_store(InMemoryStore())


def _install_reservation_claim_counter(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Count successful conditional UPDATEs that transition tr_reservation to settled=true.

    _FakeTransaction.batch_update delegates each DML statement to execute_update,
    so wrapping execute_update alone counts both standalone and batched claims once.
    """
    claims = {"count": 0}
    real_update = _FakeTransaction.execute_update

    def wrapped_update(self: Any, sql: str, *args: Any, **kwargs: Any) -> int:
        count = int(real_update(self, sql, *args, **kwargs))
        if "UPDATE tr_reservation SET settled=true" in sql and count == 1:
            claims["count"] += 1
        return count

    monkeypatch.setattr(_FakeTransaction, "execute_update", wrapped_update)
    return claims


def _older_refund_body(env: _Env) -> GatewaySettleRequest:
    return GatewaySettleRequest(
        authorization_id=env.auth.id,
        actual_input_tokens=0,
        actual_output_tokens=0,
        request_id="req-zero-reap",
        finish_reason="error",
        status="error",
        streamed=False,
        elapsed_seconds=0.5,
        selected_model=env.auth.model_id,
        selected_endpoint=env.auth.endpoint_id,
        error_status=502,
        error_type="provider_error",
    )


def _async_refund_body(env: _Env) -> dict[str, Any]:
    refund = copy.deepcopy(env.body)
    refund["terminal"].update(terminal_kind="refund", charge_micro=0)
    return refund


@pytest.fixture(autouse=True)
def _claims_and_passes_do_not_run_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """No claim's lease and no pass's budget is spent by how fast the machine is."""
    pin_every_drain(monkeypatch)


def _worker_pass() -> dict[str, Any]:
    return _drain_async(concurrency=1)


def _run_writer(env: _Env, writer: str, *, first: bool) -> Any:
    aid = env.auth.id
    rid = env.auth.credit_reservation_id
    assert rid is not None
    if writer == "reaper":
        if first:
            env.db.reservations[rid]["expires_at"] = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
            drained = settle_outbox_drain.drain_settle_outbox(10)
            assert drained["reaped"] == 0
            settle_outbox_drain.reconcile_expired_leases(env.cfg)
            assert env.db.gateway_authorizations[aid]["terminal_at"] is not None
            assert env.db.reservations[rid]["terminal_at"] is not None
            return drained
        outcome = fastpath_settle.reconcile_reaped(
            gateway._fastpath_client,
            env.store,
            aid,
            now=dt.datetime.now(dt.UTC),
            grace_seconds=300,
        )
        assert outcome == fastpath_settle.RECONCILED_SKIPPED
        drained = settle_outbox_drain.drain_settle_outbox(10)
        assert drained["reaped"] == 0
        return outcome
    if writer == "older_settle":
        return gateway._settle_gateway_authorization(
            env.older_body, success=True, settings=env.cfg,
        )["data"]
    if writer == "async_settle":
        if first:
            accepted = call(env.pair, env.body, synchronous=False, monkeypatch=env.monkeypatch)
            assert accepted.status_code == 202
            env.db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
            return _worker_pass()
        first_try = call(env.pair, env.body, synchronous=False, monkeypatch=env.monkeypatch)
        payload = json.loads(first_try.body)["data"]
        assert first_try.status_code == 200
        assert payload["acceptance"]["status"] == "sync_required"
        assert payload["reason"] == "reservation_not_open"
        synced = call(env.pair, env.body, synchronous=True, monkeypatch=env.monkeypatch)
        assert synced.status_code == 200
        view = json.loads(synced.body)["data"]["trusted_router_settlement"]
        assert view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
        return view
    if writer == "older_refund":
        data = gateway._settle_gateway_authorization(
            _older_refund_body(env), success=False, settings=env.cfg,
        )["data"]
        assert data["already_settled"] is True and data["finalization_outcome"] == "refunded"
        stored = env.store.get_gateway_authorization(aid)
        assert stored is not None and stored.settled and stored.finalization_outcome == "refunded"
        assert stored.zero_reap_at is not None and stored.finalized_generation_id is None
        return data
    if writer == "async_refund":
        accepted = call(env.pair, _async_refund_body(env), synchronous=False, monkeypatch=env.monkeypatch)
        assert accepted.status_code == 202
        env.db.settle_outbox[(aid, "refund")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        return _worker_pass()
    if writer == "drained_refund":
        env.fleet.answers["/v1/refund"] = (200, {"Status": "recorded"})
        deferred = gateway._settle_gateway_authorization(
            _older_refund_body(env), success=False, settings=env.cfg,
        )["data"]
        assert deferred["disposition"] == "intent_durable"
        env.fleet.answers["/v1/refund"] = (200, ZERO_REAP)
        row = env.db.settle_outbox[(aid, "refund")]
        assert row["status"] == "pending" and row.get("async_version") is None
        row["next_attempt_at"] = "2020-01-01T00:00:00Z"
        return settle_outbox_drain.drain_settle_outbox(10)
    raise ValueError(f"unknown writer: {writer}")


def _capture_zero_reap_state(
    env: _Env, claims: dict[str, int],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    aid = env.auth.id
    rid = env.auth.credit_reservation_id
    assert rid is not None
    raw_auth = dict(env.db.gateway_authorizations[aid])
    auth_payload = json.loads(raw_auth.pop("payload"))
    generations = _generations(env.db)
    activities = _activities(env.db, env.auth.workspace_id)
    benchmarks = _benchmarks(env.db)
    settle_benchmarks = [b for b in benchmarks if b.get("status") != "error"]
    refund_benchmarks = [b for b in benchmarks if b.get("status") == "error"]
    reservation = dict(env.db.reservations[rid])
    intents = {
        kind: row["status"]
        for (row_aid, kind), row in sorted(env.db.settle_outbox.items())
        if row_aid == aid
    }
    state = {
        "auth_cols": raw_auth,
        "auth_payload": auth_payload,
        "generations": generations,
        "activities": activities,
        "settle_benchmarks": settle_benchmarks,
        "key_usage": _key_usage_snapshot(env.db, env.key.hash),
        "credit_balance": dict(env.db.typed[CREDIT_BALANCE_TABLE][(env.auth.workspace_id, 0)]),
        "reservation": reservation,
        "reservation_claims": claims["count"],
        "intents": intents,
    }
    return state, refund_benchmarks


def _execute_order(
    monkeypatch: pytest.MonkeyPatch, first_writer: str, second_writer: str,
) -> tuple[_Env, dict[str, Any], list[dict[str, Any]]]:
    claims = _install_reservation_claim_counter(monkeypatch)
    env = _setup_env(monkeypatch)
    env.db.now = FIXED_NOW
    env.db.gateway_authorizations[env.auth.id]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
    env.db.typed[KEY_LIMIT_TABLE][(env.key.hash, 0)] = {
        "key_hash": env.key.hash, "shard": 0, "usage": 0, "byok_usage": 0, "reserved": 0,
        "day_usage": 0, "week_usage": 0, "month_usage": 0,
        "day_start": FIXED_NOW, "week_start": FIXED_NOW, "month_start": FIXED_NOW,
    }
    env.fleet.answers["/v1/disposition"] = (200, ZERO_REAP)
    env.fleet.answers["/v1/settle"] = (200, ZERO_REAP)
    env.fleet.answers["/v1/refund"] = (200, ZERO_REAP)
    _run_writer(env, first_writer, first=True)
    _run_writer(env, second_writer, first=False)
    state, refund_benchmarks = _capture_zero_reap_state(env, claims)
    return env, state, refund_benchmarks


def _normalize_zero_reap_state(
    state: dict[str, Any],
    *,
    env: _Env,
    async_settle_wire: bool,
    reaper_first: bool,
) -> dict[str, Any]:
    """Normalize only the fields that legitimately differ across runs or wires.

    Every normalized field is asserted for its own exact contract first and
    annotated with the reason it differs; every other field is compared verbatim.
    """
    out = copy.deepcopy(state)
    # key_hash and reservation_id are randomly generated per _setup_env() call.
    rid = env.auth.credit_reservation_id
    assert rid is not None
    kh = env.key.hash
    assert out["auth_cols"]["key_hash"] == kh
    assert out["auth_cols"]["reservation_id"] == rid
    out["auth_cols"]["key_hash"] = "<key_hash>"
    out["auth_cols"]["reservation_id"] = "<reservation_id>"
    out["auth_payload"]["key_hash"] = "<key_hash>"
    out["auth_payload"]["credit_reservation_id"] = "<reservation_id>"
    # created_at on authorization and generation uses wall-clock time at test setup.
    assert out["auth_cols"]["created_at"] is not None
    assert out["auth_payload"]["created_at"] is not None
    out["auth_cols"]["created_at"] = "<created_at>"
    out["auth_payload"]["created_at"] = "<created_at>"
    # terminal_at is stamped from wall-clock now when retention starts (datetime from
    # reaper start_retention, ISO string from outbox done-mark).
    assert out["auth_cols"]["terminal_at"] is not None
    assert out["reservation"]["terminal_at"] is not None
    out["auth_cols"]["terminal_at"] = "<terminal_at>"
    out["reservation"]["terminal_at"] = "<terminal_at>"
    # A reaper-first run moves the reservation's expiry into the past, so the
    # reaper finds it; the others leave the fixture's (2099-01-01T00:00:00Z).
    if reaper_first:
        assert out["reservation"]["expires_at"] != "2099-01-01T00:00:00Z"
    else:
        assert str(out["reservation"]["expires_at"]).startswith("2099-01-01")
    out["reservation"]["expires_at"] = "<expires_at>"
    out["reservation"]["reservation_id"] = "<reservation_id>"
    out["reservation"]["key_hash"] = "<key_hash>"
    # key_usage stores key_hash per fixture run; values must stay all zero.
    assert out["key_usage"][0]["key_hash"] == kh
    out["key_usage"][0]["key_hash"] = "<key_hash>"

    assert len(out["generations"]) == 1
    gen = out["generations"][0]
    assert gen["key_hash"] == kh and gen["created_at"] is not None
    gen["key_hash"] = "<key_hash>"
    gen["created_at"] = "<created_at>"

    assert len(out["activities"]) == 1
    act = out["activities"][0]
    for ts_field in ("created_at", "occurred_at", "event_time"):
        if ts_field in act:
            assert act[ts_field] is not None
            act[ts_field] = f"<{ts_field}>"
    # key_id in activity is hashed from the per-run random key_hash.
    assert act["key_id"]
    act["key_id"] = "<key_id>"
    # request_id, elapsed_milliseconds, speed_tokens_per_second and route_type differ
    # between older wire and async-v1 because async-v1's strict envelope omits
    # request_id and elapsed_seconds (synthesizing a deterministic req-* id) and
    # sends route_type="chat.completions".
    if async_settle_wire:
        assert gen["request_id"].startswith("req-") and gen["request_id"] != "req-zero-reap"
        assert gen["elapsed_milliseconds"] is None
        assert gen["speed_tokens_per_second"] == 0.0
        assert gen["route_type"] == "chat.completions"
    else:
        assert gen["request_id"] == "req-zero-reap"
        assert gen["elapsed_milliseconds"] == 1000
        assert gen["speed_tokens_per_second"] == 40.0
        assert gen["route_type"] is None
    for wire_field in ("request_id", "elapsed_milliseconds", "speed_tokens_per_second", "route_type"):
        gen[wire_field] = f"<wire:{wire_field}>"
        act[wire_field] = f"<wire:{wire_field}>"
    if "request_id" in out["auth_payload"]:
        out["auth_payload"]["request_id"] = "<wire:request_id>"
    if "finalized_request_id" in out["auth_payload"]:
        out["auth_payload"]["finalized_request_id"] = "<wire:request_id>"

    assert len(out["settle_benchmarks"]) == 1
    bench = out["settle_benchmarks"][0]
    assert bench["created_at"] is not None
    bench["created_at"] = "<created_at>"
    # Benchmark JSON omits None elapsed/speed fields, so align the two wires' timing and route fields.
    if async_settle_wire:
        assert bench.get("elapsed_milliseconds") is None
        assert bench.get("speed_tokens_per_second") is None
        assert bench.get("route_type") == "chat.completions"
    else:
        assert bench["elapsed_milliseconds"] == 1000
        assert bench["speed_tokens_per_second"] == 40.0
        assert bench.get("route_type") is None
    for wire_field in ("elapsed_milliseconds", "speed_tokens_per_second", "route_type"):
        bench[wire_field] = f"<wire:{wire_field}>"
    return out


_ORDER_CASES = [
    pytest.param(
        "reaper", "older_settle", False, {}, False, True,
        id="test_zero_reap_reaper_then_older_wire_settle",
    ),
    pytest.param(
        "reaper", "async_settle", False, {}, True, True,
        id="test_zero_reap_reaper_then_async_v1_settle",
    ),
    pytest.param(
        "older_settle", "reaper", False, {"settle": "done"}, False, False,
        id="test_zero_reap_older_wire_settle_then_reaper",
    ),
    pytest.param(
        "async_settle", "reaper", False, {"settle": "done"}, True, False,
        id="test_zero_reap_async_v1_settle_then_reaper",
    ),
    pytest.param(
        "older_refund", "older_settle", True, {"refund": "done"}, False, False,
        id="test_zero_reap_older_wire_refund_then_older_wire_settle",
    ),
    pytest.param(
        "older_refund", "async_settle", True, {"refund": "done"}, True, False,
        id="test_zero_reap_older_wire_refund_then_async_v1_settle",
    ),
    pytest.param(
        "async_refund", "async_settle", False, {"refund": "done"}, True, False,
        id="test_zero_reap_async_v1_refund_then_async_v1_settle",
    ),
    pytest.param(
        "async_refund", "older_settle", False, {"refund": "done"}, False, False,
        id="test_zero_reap_async_v1_refund_then_older_wire_settle",
    ),
    pytest.param(
        "drained_refund", "older_settle", False, {"refund": "done"}, False, False,
        id="test_zero_reap_drained_refund_then_settle",
    ),
]


@pytest.mark.parametrize(
    ("first_writer", "second_writer", "expect_refund_benchmark", "expected_intents", "async_settle_wire", "reaper_first"),
    _ORDER_CASES,
)
def test_zero_reap_writer_order(
    monkeypatch: pytest.MonkeyPatch,
    first_writer: str,
    second_writer: str,
    expect_refund_benchmark: bool,
    expected_intents: dict[str, str],
    async_settle_wire: bool,
    reaper_first: bool,
) -> None:
    """Every writer ordering around a zero reap produces the same end state."""
    ref_env, ref_raw, ref_refund_benches = _execute_order(monkeypatch, "reaper", "older_settle")
    assert ref_refund_benches == []
    expected_gid = generation_id_for_authorization(ref_env.auth.id)
    expected = _normalize_zero_reap_state(ref_raw, env=ref_env, async_settle_wire=False, reaper_first=True)
    # Verify the canonical reference itself carries the required contract values.
    assert expected["auth_cols"]["settled"] is True
    assert expected["auth_cols"]["finalization_outcome"] == "refunded"
    assert expected["auth_cols"]["finalized_cost_microdollars"] == 0
    assert expected["auth_cols"]["zero_reap_at"] == FIXED_NOW
    assert expected["auth_cols"]["finalized_generation_id"] == expected_gid
    assert "zero_reap_at" not in expected["auth_payload"]
    assert expected["auth_payload"]["finalization_outcome"] == "refunded"
    assert expected["auth_payload"]["finalized_cost_microdollars"] == 0
    assert expected["auth_payload"]["finalized_usage_type"] == "Credits"
    assert expected["auth_payload"]["finalized_generation_id"] == expected_gid
    assert expected["auth_payload"]["finalized_input_tokens"] == 90
    assert expected["auth_payload"]["finalized_output_tokens"] == 40
    assert expected["auth_payload"]["finalized_model_id"] == MODEL
    assert expected["auth_payload"]["finalized_provider"] == ref_env.auth.provider
    assert expected["generations"][0]["id"] == expected_gid
    assert expected["generations"][0]["total_cost_microdollars"] == 0
    assert expected["generations"][0]["app_markup_microdollars"] == 0
    assert expected["generations"][0]["custom_model_markup_microdollars"] == 0
    assert expected["generations"][0].get("settled_from") != "heartbeat"
    assert expected["activities"][0]["generation_id"] == expected_gid
    assert expected["activities"][0]["total_cost_microdollars"] == 0
    assert expected["settle_benchmarks"][0]["total_cost_microdollars"] == 0
    assert expected["key_usage"][0]["usage"] == 0
    assert expected["key_usage"][0]["byok_usage"] == 0
    assert expected["key_usage"][0]["reserved"] == 0
    assert expected["reservation"]["settled"] is True
    assert expected["reservation"]["actual_micro"] == 0
    assert expected["reservation"]["settled_usage_type"] == "Credits"
    assert expected["reservation_claims"] == 1

    env, raw, refund_benchmarks = _execute_order(monkeypatch, first_writer, second_writer)
    # Refund benchmark is emitted only when a refund runs first inline on the older route.
    if expect_refund_benchmark:
        assert len(refund_benchmarks) == 1
        assert refund_benchmarks[0]["total_cost_microdollars"] == 0
        assert refund_benchmarks[0]["status"] == "error"
    else:
        assert refund_benchmarks == []

    actual = _normalize_zero_reap_state(
        raw, env=env, async_settle_wire=async_settle_wire, reaper_first=reaper_first,
    )
    # Which intents exist depends on which writer arrived while the row was still open:
    # reaper creates none; a settle after the row is already settled answers from the row
    # (older wire replay path or async-v1 sync_required -> synchronous finish) without
    # inserting a new settle intent. Every intent that was created must be done.
    assert actual.pop("intents") == expected_intents
    expected_without_intents = {k: v for k, v in expected.items() if k != "intents"}
    assert actual == expected_without_intents


def _stream_settings() -> Any:
    return _pilot(
        stage_d_heartbeat_enabled=True,
        stage_d_eligibility_enabled=True,
        stage_d_pilot_workspace_ids=WORKSPACE,
        fastpath_pilot_streams=True,
        reap_snapshot_booking_enabled=True,
        fastpath_heartbeat_fields=True,
    )


def _send_heartbeat(
    authorization_id: str,
    *,
    seq: int,
    endpoint_id: str,
    counts: dict[str, int],
    settings: Any,
) -> dict[str, Any]:
    payload = {
        "authorization_id": authorization_id,
        "seq": seq,
        "started_at_ms": HB_STARTED_AT_MS,
        "selected_endpoint_id": endpoint_id,
        "usage": dict(counts),
        "elapsed_ms": seq * 1000,
        "stream": True,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    return gateway._heartbeat_gateway_sync(_request(), body, settings, raw)


def _authorize_leased_stream(fleet: _Fleet, *, settings: Any) -> tuple[Any, Any, Any, dict[str, Any]]:  # noqa: F811
    store, database, key = _seed()
    _declared_boot(store, declares=True)
    database.now = FIXED_NOW
    database.typed[KEY_LIMIT_TABLE][(key.hash, 0)] = {
        "key_hash": key.hash, "shard": 0, "usage": 0, "byok_usage": 0, "reserved": 0,
        "day_usage": 0, "week_usage": 0, "month_usage": 0,
        "day_start": FIXED_NOW, "week_start": FIXED_NOW, "month_start": FIXED_NOW,
    }
    fleet.answers["/v1/authorize"] = (
        200,
        {"Status": "admitted", "Envelope": "sealed-pilot", "EndOfLife": "2099-01-01T00:00:00Z"},
    )
    authorized = gateway._authorize_gateway_sync(
        _request(),
        _body(key.hash, stream=True, estimated_input_tokens=300, max_output_tokens=300),
        settings,
    )["data"]
    auth = store.get_gateway_authorization(authorized["authorization_id"])
    assert auth is not None and auth.fastpath_envelope == "sealed-pilot"
    assert auth.pricing_snapshot is not None
    return store, database, key, authorized


@pytest.mark.parametrize("writer", ["reaper", "settle", "refund"])
def test_heartbeat_committed_forward_failed_reaps_as_zero(
    fleet: _Fleet, writer: str,  # noqa: F811
) -> None:
    """A heartbeat committed locally whose forward fails is ignored when the lease answers seq 0."""
    settings = _stream_settings()
    store, database, key, authorized = _authorize_leased_stream(fleet, settings=settings)
    aid = authorized["authorization_id"]
    endpoint_id = authorized["endpoint_id"]

    fleet.answers["/v1/heartbeat"] = HB_FAIL
    with pytest.raises(HTTPException) as caught:
        _send_heartbeat(aid, seq=1, endpoint_id=endpoint_id, counts=HB_COUNTS_ZERO_REAP, settings=settings)
    assert caught.value.status_code == 503

    open_auth = store.get_gateway_authorization(aid)
    assert open_auth is not None and not open_auth.settled
    assert open_auth.heartbeat_seq == 1 and open_auth.started_at is not None
    assert open_auth.delivered_usage is not None
    assert json.loads(open_auth.delivered_usage)["input_tokens"] == HB_COUNTS_ZERO_REAP["input_tokens"]
    assert json.loads(open_auth.delivered_usage)["output_tokens"] == HB_COUNTS_ZERO_REAP["output_tokens"]

    fleet.answers["/v1/disposition"] = (200, ZERO_REAP)
    fleet.answers["/v1/settle"] = (200, ZERO_REAP)
    fleet.answers["/v1/refund"] = (200, ZERO_REAP)
    expected_gid = generation_id_for_authorization(aid)

    if writer == "reaper":
        database.gateway_authorizations[aid]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
        _expire(database, open_auth)
        drained = settle_outbox_drain.drain_settle_outbox(10)
        assert drained["reaped"] == 0
        settle_outbox_drain.reconcile_expired_leases(settings)
        assert database.gateway_authorizations[aid]["terminal_at"] is not None
        assert database.reservations[open_auth.credit_reservation_id]["terminal_at"] is not None
    elif writer == "settle":
        gateway._settle_gateway_authorization(_settle_body(authorized, success=True), success=True, settings=settings)
    else:
        gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=settings)

    after_first = store.get_gateway_authorization(aid)
    assert after_first is not None and after_first.settled
    assert after_first.finalization_outcome == "refunded"
    assert after_first.finalized_cost_microdollars == 0
    assert after_first.finalized_usage_type == "Credits"
    assert after_first.zero_reap_at == FIXED_ISO
    assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] == 0
    assert _credit(database)["total_usage"] == 0 and _credit(database)["reserved"] == 0
    if writer in ("reaper", "refund"):
        assert after_first.finalized_generation_id is None
        assert after_first.finalized_input_tokens == 0 and after_first.finalized_output_tokens == 0
        assert _generations(database) == []
        assert _activities(database, WORKSPACE) == []

    # A settle after the mark adds its own records at zero cost (or replays as a no-op if settle-first).
    gateway._settle_gateway_authorization(_settle_body(authorized, success=True), success=True, settings=settings)
    finalized = store.get_gateway_authorization(aid)
    assert finalized is not None and finalized.finalization_outcome == "refunded"
    assert finalized.finalized_cost_microdollars == 0
    assert finalized.finalized_generation_id == expected_gid
    assert finalized.finalized_input_tokens == 90 and finalized.finalized_output_tokens == 40
    assert database.gateway_authorizations[aid]["finalized_generation_id"] == expected_gid
    (gen,) = _generations(database)
    assert gen["id"] == expected_gid and gen["total_cost_microdollars"] == 0
    assert gen["tokens_prompt"] == 90 and gen["tokens_completion"] == 40
    assert gen.get("settled_from") != "heartbeat"
    (act,) = _activities(database, WORKSPACE)
    assert act["generation_id"] == expected_gid and act["total_cost_microdollars"] == 0
    settle_benches = [b for b in _benchmarks(database) if b.get("status") != "error"]
    refund_benches = [b for b in _benchmarks(database) if b.get("status") == "error"]
    assert len(settle_benches) == 1 and settle_benches[0]["total_cost_microdollars"] == 0
    assert len(refund_benches) == (1 if writer == "refund" else 0)
    assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] == 0


def test_heartbeat_committed_forward_failed_reaps_earlier_snapshot(
    fleet: _Fleet,  # noqa: F811
) -> None:
    """When heartbeat 2 commits locally with a failed forward, the reap uses heartbeat 1's snapshot."""
    settings = _stream_settings()
    snapshots: dict[str, dict[str, Any]] = {}

    for path in ("reaper", "late_settle", "late_refund", "drained_settle"):
        fleet.seen.clear()
        store, database, key, authorized = _authorize_leased_stream(fleet, settings=settings)
        aid = authorized["authorization_id"]
        database.gateway_authorizations[aid]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
        endpoint_1 = authorized["endpoint_id"]

        fleet.answers["/v1/heartbeat"] = HB_ACCEPT
        hb1 = _send_heartbeat(aid, seq=1, endpoint_id=endpoint_1, counts=HB_COUNTS_1, settings=settings)
        assert hb1["accepted"] is True and hb1["seq"] == 1
        charge_1 = int(hb1["running_micro"])
        assert charge_1 > 0

        # Heartbeat 2 with higher counts commits to the row even when the forward fails.
        fleet.answers["/v1/heartbeat"] = HB_FAIL
        with pytest.raises(HTTPException) as caught:
            _send_heartbeat(aid, seq=2, endpoint_id=endpoint_1, counts=HB_COUNTS_2, settings=settings)
        assert caught.value.status_code == 503
        after_hb2 = store.get_gateway_authorization(aid)
        assert after_hb2 is not None and after_hb2.heartbeat_seq == 2
        assert after_hb2.delivered_usage is not None and after_hb2.pricing_snapshot is not None
        assert json.loads(after_hb2.delivered_usage)["output_tokens"] == HB_COUNTS_2["output_tokens"]
        charge_2 = delivered_usage_charge_microdollars(
            after_hb2, parse_pricing_snapshot(after_hb2.pricing_snapshot),
            after_hb2.provider, endpoint_1, HB_COUNTS_2,
        )
        assert charge_2 > charge_1
        # The heartbeat transaction forbids changing selected_endpoint_id after seq 1, so set
        # another endpoint directly on the row to ensure the reap reads snapshot.endpoint instead.
        database.gateway_authorizations[aid]["selected_endpoint_id"] = ALT_ENDPOINT
        after_ep = store.get_gateway_authorization(aid)
        assert after_ep is not None and after_ep.selected_endpoint_id == ALT_ENDPOINT

        snap_1 = {"counts": dict(HB_COUNTS_1), "endpoint": endpoint_1, "charge": charge_1}
        fleet.answers["/v1/disposition"] = (
            200,
            {
                "Status": "settled", "Outcome": "reaped_snapshot", "Cost": charge_1,
                "CostKnown": True, "SnapshotSeq": 1, "Snapshot": snap_1,
            },
        )
        won_reap = (
            200,
            {
                "Status": "won", "Kind": "reap", "Charge": charge_1,
                "SnapshotSeq": 1, "Snapshot": snap_1,
            },
        )
        fleet.answers["/v1/settle"] = won_reap
        fleet.answers["/v1/refund"] = won_reap

        if path == "reaper":
            _expire(database, after_ep)
            settle_outbox_drain.drain_settle_outbox(10)
            settle_outbox_drain.reconcile_expired_leases(settings)
        elif path == "late_settle":
            gateway._settle_gateway_authorization(_settle_body(authorized, success=True), success=True, settings=settings)
        elif path == "late_refund":
            gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=settings)
        else:
            fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
            gateway._settle_gateway_authorization(_settle_body(authorized, success=True), success=True, settings=settings)
            row = database.settle_outbox[(aid, "settle")]
            assert row["status"] == "pending"
            row["next_attempt_at"] = "2020-01-01T00:00:00Z"
            fleet.answers["/v1/settle"] = won_reap
            settle_outbox_drain.drain_settle_outbox(10)
            assert database.settle_outbox[(aid, "settle")]["status"] == "done"

        finalized = store.get_gateway_authorization(aid)
        assert finalized is not None and finalized.settled
        _uncached, expected_prompt = normalized_delivered_prompt(
            finalized.provider, HB_COUNTS_1, model_id=MODEL,
        )
        assert finalized.finalization_outcome == "reaped_snapshot"
        assert finalized.finalized_cost_microdollars == charge_1
        assert finalized.finalized_usage_type == "Credits"
        assert finalized.zero_reap_at is None
        assert finalized.finalized_provider == after_ep.provider
        assert finalized.finalized_model_id == MODEL
        assert finalized.finalized_input_tokens == expected_prompt
        assert finalized.finalized_output_tokens == HB_COUNTS_1["output_tokens"]
        assert finalized.finalized_cached_input_tokens == HB_COUNTS_1["cache_read_input_tokens"]
        assert finalized.finalized_reasoning_tokens == HB_COUNTS_1["reasoning_tokens"]
        assert finalized.finalized_provider != "alt-provider"
        assert finalized.finalized_model_id != "alt-vendor/alt-model"

        (gen,) = _generations(database)
        assert gen["total_cost_microdollars"] == charge_1
        assert gen["provider"] == after_ep.provider and gen["model"] == MODEL
        assert gen["tokens_prompt"] == expected_prompt
        assert gen["tokens_completion"] == HB_COUNTS_1["output_tokens"]
        assert gen["cached_input_tokens"] == HB_COUNTS_1["cache_read_input_tokens"]
        assert gen["reasoning_tokens"] == HB_COUNTS_1["reasoning_tokens"]
        assert gen["finish_reason"] == "reaped_snapshot" and gen["settled_from"] == "heartbeat"

        (act,) = _activities(database, WORKSPACE)
        assert act["generation_id"] == gen["id"]
        assert act["total_cost_microdollars"] == charge_1
        assert _benchmarks(database) == []
        assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] == charge_1
        assert _credit(database)["total_usage"] == 0 and _credit(database)["reserved"] == 0

        # Normalize per-run identifiers, derived hashes/scopes and wall-clock timestamps.
        raw_auth = dict(database.gateway_authorizations[aid])
        auth_payload = json.loads(raw_auth.pop("payload"))
        assert raw_auth["terminal_at"] is not None
        assert raw_auth["heartbeat_hash"] == after_hb2.heartbeat_hash
        assert auth_payload.get("heartbeat_hash") == after_hb2.heartbeat_hash
        raw_auth["authorization_id"] = "<aid>"
        raw_auth["reservation_id"] = "<rid>"
        raw_auth["key_hash"] = "<key_hash>"
        raw_auth["idempotency_fingerprint"] = "<idemp_fp>"
        raw_auth["heartbeat_hash"] = "<hb_hash>"
        raw_auth["created_at"] = "<ts>"
        raw_auth["terminal_at"] = "<ts>"
        raw_auth["heartbeat_at"] = "<ts>"
        auth_payload["id"] = "<aid>"
        auth_payload["credit_reservation_id"] = "<rid>"
        auth_payload["key_hash"] = "<key_hash>"
        auth_payload["finalized_generation_id"] = "<gid>"
        if "idempotency_fingerprint" in auth_payload:
            auth_payload["idempotency_fingerprint"] = "<idemp_fp>"
        if "idempotency_key" in auth_payload:
            assert auth_payload["idempotency_key"] == after_hb2.idempotency_key
            auth_payload["idempotency_key"] = "<idemp_key>"
        auth_payload["heartbeat_hash"] = "<hb_hash>"
        auth_payload["created_at"] = "<ts>"
        if "heartbeat_at" in auth_payload:
            auth_payload["heartbeat_at"] = "<ts>"
        norm_gen = dict(gen)
        norm_gen["id"] = "<gid>"
        norm_gen["request_id"] = "<req>"
        norm_gen["key_hash"] = "<key_hash>"
        norm_gen["created_at"] = "<ts>"
        norm_act = dict(act)
        norm_act["generation_id"] = "<gid>"
        if "request_id" in norm_act:
            norm_act["request_id"] = "<req>"
        if "key_id" in norm_act:
            norm_act["key_id"] = "<key_id>"
        for ts_field in ("created_at", "occurred_at", "event_time"):
            if ts_field in norm_act:
                norm_act[ts_field] = "<ts>"
        assert finalized.credit_reservation_id is not None
        res = dict(database.reservations[finalized.credit_reservation_id])
        assert res["terminal_at"] is not None
        res["reservation_id"] = "<rid>"
        res["authorization_id"] = "<aid>"
        res["key_hash"] = "<key_hash>"
        res["idempotency_scope"] = "<idemp_scope>"
        res["idempotency_fingerprint"] = "<idemp_fp>"
        res["created_at"] = "<ts>"
        res["expires_at"] = "<ts>"
        res["terminal_at"] = "<ts>"
        key_row = dict(database.typed[KEY_LIMIT_TABLE][(key.hash, 0)])
        key_row["key_hash"] = "<key_hash>"
        snapshots[path] = {
            "auth_cols": raw_auth,
            "auth_payload": auth_payload,
            "generation": norm_gen,
            "activity": norm_act,
            "reservation": res,
            "key_row": key_row,
            "credit": _credit(database),
            "benchmarks": _benchmarks(database),
        }

    baseline = snapshots["reaper"]
    for path in ("late_settle", "late_refund", "drained_settle"):
        assert snapshots[path] == baseline, path


@pytest.mark.parametrize("cost", [0, 55], ids=["cost_zero", "cost_positive"])
@pytest.mark.parametrize("heartbeated", [False, True], ids=["plain", "heartbeated"])
def test_reaper_reads_an_answer_without_a_sequence_as_undecided(
    fleet: _Fleet, cost: int, heartbeated: bool,  # noqa: F811
) -> None:
    """A settled reaped_snapshot with no SnapshotSeq stays undecided across reaper, settle and refund."""
    answer = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": cost, "CostKnown": True}

    def open_row() -> tuple[Any, Any, Any, dict[str, Any]]:
        store, database, key = _seed()
        if heartbeated:
            authorized = _leased_stream(store, database, key)
        else:
            authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
        return store, database, key, authorized

    # Reaper: leaves the row open, pushes expiry out, writes nothing else.
    store, database, key, authorized = open_row()
    auth = store.get_gateway_authorization(authorized["authorization_id"])
    assert auth is not None and auth.credit_reservation_id is not None
    now = _expire(database, auth)
    old_expiry = database.reservations[auth.credit_reservation_id]["expires_at"]
    auth_before = copy.deepcopy(database.gateway_authorizations[auth.id])
    credit_before = _credit(database)
    fleet.seen.clear()
    fleet.answers["/v1/disposition"] = (200, answer)
    outcome = fastpath_settle.reconcile_reaped(
        gateway._fastpath_client, store, auth.id, now=now, grace_seconds=300,
    )
    assert outcome == fastpath_settle.RECONCILED_PENDING
    assert database.gateway_authorizations[auth.id] == auth_before
    res_after = database.reservations[auth.credit_reservation_id]
    assert not res_after["settled"] and res_after["expires_at"] > old_expiry
    assert _generations(database) == []
    assert _activities(database, WORKSPACE) == []
    assert _benchmarks(database) == []
    assert _credit(database) == credit_before
    assert "/v1/refund" not in fleet.paths()

    # Settle: undecided, intent stays pending, no refund, no generation.
    store, database, key, authorized = open_row()
    aid = authorized["authorization_id"]
    fleet.answers["/v1/settle"] = (200, answer)
    data = gateway._settle_gateway_authorization(_settle_body(authorized, success=True), success=True, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable"
    assert database.settle_outbox[(aid, "settle")]["status"] == "pending"
    still = store.get_gateway_authorization(aid)
    assert still is not None and not still.settled and still.zero_reap_at is None
    assert _generations(database) == [] and _activities(database, WORKSPACE) == [] and _benchmarks(database) == []

    # Refund: undecided, intent stays pending, no refund, no generation.
    store, database, key, authorized = open_row()
    aid = authorized["authorization_id"]
    fleet.answers["/v1/refund"] = (200, answer)
    data = gateway._settle_gateway_authorization(_settle_body(authorized, success=False), success=False, settings=_pilot())["data"]
    assert data["disposition"] == "intent_durable"
    assert database.settle_outbox[(aid, "refund")]["status"] == "pending"
    still = store.get_gateway_authorization(aid)
    assert still is not None and not still.settled and still.zero_reap_at is None
    assert _generations(database) == [] and _activities(database, WORKSPACE) == [] and _benchmarks(database) == []


_SAMPLE_SNAP = fd.ReapSnapshot(counts=dict(HB_COUNTS_1), endpoint="m@p/default", charge=55)
_ZERO_SNAP = fd.ReapSnapshot(counts=dict(HB_COUNTS_1), endpoint="m@p/default", charge=0)


def _disp(
    seq: int | None,
    snapshot: fd.ReapSnapshot | None = None,
    *,
    cost: int = 0,
    cost_known: bool = True,
) -> fd.Disposition:
    return fd.Disposition(
        status="settled", outcome="reaped_snapshot", cost=cost, cost_known=cost_known,
        snapshot_seq=seq, snapshot=snapshot,
    )


def _term(seq: int | None, snapshot: fd.ReapSnapshot | None = None, *, charge: int = 55) -> fd.Terminal:
    return fd.Terminal(
        status="won", kind="reap", charge=charge, outcome="", cost=0, cost_known=False,
        snapshot_seq=seq, snapshot=snapshot,
    )


@pytest.mark.parametrize(
    ("answer", "closed", "kind", "priced", "expected", "error_prefix"),
    [
        pytest.param(_disp(None, cost=0), True, None, None, None, None, id="missing_seq_zero_cost"),
        pytest.param(_disp(None, cost=55), True, None, None, None, None, id="missing_seq_nonzero_cost"),
        pytest.param(_term(None), False, "settle", 300, None, None, id="missing_seq_terminal"),
        pytest.param(
            _disp(2, None, cost=40), True, None, None, None,
            "fastpath leased reap without a snapshot ",
            id="seq_positive_no_snapshot",
        ),
        pytest.param(
            _disp(0, cost=0), True, None, None,
            fastpath_settle.Decision(success=False, charge=0, generation=None, closed=True, zero_reap=True),
            None,
            id="accept_zero_reap_closed",
        ),
        pytest.param(
            _term(3, _SAMPLE_SNAP, charge=55), False, "settle", 300,
            fastpath_settle.Decision(
                success=True, charge=55, generation=None,
                outcome=fastpath_settle.REAPED_SNAPSHOT, closed=False, zero_reap=False, reap_snapshot=_SAMPLE_SNAP,
            ),
            None,
            id="accept_snapshot_reap_terminal",
        ),
        pytest.param(
            _disp(1, _SAMPLE_SNAP, cost=55), True, None, None,
            fastpath_settle.Decision(
                success=True, charge=55, generation=None,
                outcome=fastpath_settle.REAPED_SNAPSHOT, closed=False, zero_reap=False, reap_snapshot=_SAMPLE_SNAP,
            ),
            None,
            id="accept_snapshot_reap_disposition",
        ),
        pytest.param(
            _disp(1, _ZERO_SNAP, cost=0), True, None, None,
            fastpath_settle.Decision(
                success=True, charge=0, generation=None,
                outcome=fastpath_settle.REAPED_SNAPSHOT, closed=False, zero_reap=False, reap_snapshot=_ZERO_SNAP,
            ),
            None,
            id="accept_snapshot_reap_zero_charge",
        ),
    ],
)
def test_read_reap_table(
    caplog: pytest.LogCaptureFixture,
    answer: fd.Terminal | fd.Disposition,
    closed: bool,
    kind: str | None,
    priced: int | None,
    expected: fastpath_settle.Decision | None,
    error_prefix: str | None,
) -> None:
    """Every parser-valid shape of _read_reap, including its missing-snapshot ERROR log."""
    caplog.set_level(logging.INFO, logger="trusted_router.fastpath")
    actual = fastpath_settle._read_reap(
        "gwa-table-1",
        answer,
        kind=kind,
        priced=priced,
        closed=closed,
    )
    assert actual == expected
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    if error_prefix is None:
        assert errors == []
    else:
        assert len(errors) == 1
        assert errors[0].getMessage().startswith(error_prefix)


_SNAP_55_JSON = {"counts": dict(HB_COUNTS_1), "endpoint": "m@p/default", "charge": 55}
_SNAP_0_JSON = {"counts": dict(HB_COUNTS_1), "endpoint": "m@p/default", "charge": 0}


@pytest.mark.parametrize(
    ("answer", "for_reaper"),
    [
        pytest.param(
            {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": -1},
            True, id="negative_seq",
        ),
        pytest.param(
            {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 40, "CostKnown": True, "SnapshotSeq": 0},
            True, id="seq_zero_with_cost",
        ),
        pytest.param(
            {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": False, "SnapshotSeq": 0},
            True, id="seq_zero_unknown_cost",
        ),
        pytest.param(
            {
                "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True,
                "SnapshotSeq": 0, "Snapshot": _SNAP_0_JSON,
            },
            True, id="seq_zero_with_snapshot",
        ),
        pytest.param(
            {
                "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 40, "CostKnown": True,
                "SnapshotSeq": 2, "Snapshot": _SNAP_55_JSON,
            },
            True, id="seq_positive_charge_mismatch",
        ),
        pytest.param(
            {
                "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": False,
                "SnapshotSeq": 2, "Snapshot": _SNAP_55_JSON,
            },
            True, id="seq_positive_unknown_cost",
        ),
        pytest.param(
            {"Status": "won", "Kind": "reap", "Charge": 0, "SnapshotSeq": 0},
            False, id="won_reap_seq_zero",
        ),
        pytest.param(
            {"Status": "won", "Kind": "reap", "Charge": 40, "SnapshotSeq": 2, "Snapshot": _SNAP_55_JSON},
            False, id="won_reap_charge_mismatch",
        ),
    ],
)
def test_contradictory_reap_answer_rejected_by_client_leaves_row_open(
    fleet: _Fleet, caplog: pytest.LogCaptureFixture, answer: dict[str, Any], for_reaper: bool,  # noqa: F811
) -> None:
    """Contradictory reap answers are refused by FrontDoorClient._read_answer on
    the route, the drain and the reaper, leaving the row open and booking nothing."""

    def assert_open_unbooked(
        store: Any, database: Any, key: Any, aid: str, credit_before: dict[str, Any], key_before: dict[int, dict[str, Any]],
    ) -> None:
        still = store.get_gateway_authorization(aid)
        assert still is not None and not still.settled and still.zero_reap_at is None
        assert still.credit_reservation_id is not None
        assert not database.reservations[still.credit_reservation_id]["settled"]
        assert (_generations(database), _activities(database, WORKSPACE), _benchmarks(database)) == ([], [], [])
        assert _credit(database) == credit_before
        assert _key_usage_snapshot(database, key.hash) == key_before

    # Route (settle and refund).
    for success, path, kind in ((True, "/v1/settle", "settle"), (False, "/v1/refund", "refund")):
        store, database, key = _seed()
        authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
        aid = authorized["authorization_id"]
        credit_before, key_before = _credit(database), _key_usage_snapshot(database, key.hash)
        fleet.answers[path] = (200, answer)
        data = gateway._settle_gateway_authorization(
            _settle_body(authorized, success=success), success=success, settings=_pilot(),
        )["data"]
        assert data["disposition"] == "intent_durable"
        assert database.settle_outbox[(aid, kind)]["status"] == "pending"
        assert_open_unbooked(store, database, key, aid, credit_before, key_before)

    # Drain (settle deferred as recorded, then answered with the contradictory reap).
    store, database, key = _seed()
    authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    aid = authorized["authorization_id"]
    credit_before, key_before = _credit(database), _key_usage_snapshot(database, key.hash)
    fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
    gateway._settle_gateway_authorization(_settle_body(authorized, success=True), success=True, settings=_pilot())
    database.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    fleet.answers["/v1/settle"] = (200, answer)
    settle_outbox_drain.drain_settle_outbox(10)
    assert database.settle_outbox[(aid, "settle")]["status"] == "pending"
    assert_open_unbooked(store, database, key, aid, credit_before, key_before)

    # Reaper (disposition answer).
    if for_reaper:
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="trusted_router.fastpath")
        store, database, key = _seed()
        authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
        aid = authorized["authorization_id"]
        auth = store.get_gateway_authorization(aid)
        assert auth is not None
        database.gateway_authorizations[aid]["lease_id"] = "AbCdEfGhIjKlMnOpQrSt0_"
        _expire(database, auth)
        credit_before, key_before = _credit(database), _key_usage_snapshot(database, key.hash)
        fleet.answers["/v1/disposition"] = (200, answer)
        drained = settle_outbox_drain.drain_settle_outbox(10)
        assert drained["reaped"] == 0
        settle_outbox_drain.reconcile_expired_leases(_pilot())
        assert_open_unbooked(store, database, key, aid, credit_before, key_before)
        assert any(
            "fastpath leased reap disposition unanswered" in r.getMessage()
            and "why=/v1/disposition: malformed answer" in r.getMessage()
            for r in caplog.records
        )


@pytest.mark.parametrize("via", ["route", "drain"])
def test_zero_reap_records_credits_when_terminal_is_byok(
    monkeypatch: pytest.MonkeyPatch, via: str,
) -> None:
    """A BYOK terminal meeting a zero reap still records Credits usage type."""
    env = _setup_env(monkeypatch)
    env.db.now = FIXED_NOW
    env.fleet.answers["/v1/settle"] = (200, ZERO_REAP)
    aid = env.auth.id
    typed_store = gateway.typed_billing_store(env.store)
    assert typed_store is not None
    gen = env.sample_generation()
    intent = SettleOutboxRow(
        authorization_id=aid,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=306,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=env.auth.endpoint_id,
        model_id=env.auth.model_id,
        selected_usage_type="BYOK",
        settle_body=env.older_body.model_dump_json(exclude_none=True),
    )
    if via == "route":
        gateway._settle_leased_authorization(
            env.auth,
            settings=env.cfg,
            success=True,
            actual_cost=306,
            selected_usage_type="BYOK",
            generation=gen,
            refund_benchmark=None,
            settle_intent=intent,
            typed_store=typed_store,
            background_tasks=None,
            customer_billing_event=True,
            generation_model_id=env.auth.model_id,
            generation_provider=env.auth.provider,
        )
    else:
        outcome = settle_outbox_apply._apply_leased(
            intent,
            env.auth,
            typed_store,
            success=True,
            usage_type=UsageType.BYOK,
            generation=gen,
        )
        assert outcome == settle_outbox_apply.ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE

    stored = env.store.get_gateway_authorization(aid)
    assert stored is not None and stored.settled
    assert stored.finalization_outcome == "refunded"
    assert stored.finalized_usage_type == "Credits"
    assert stored.zero_reap_at == FIXED_ISO


@pytest.mark.parametrize("via", ["route", "store"])
def test_zero_reap_settle_first_omits_refund_benchmark(
    monkeypatch: pytest.MonkeyPatch, via: str,
) -> None:
    """A settle-first zero reap writes only the settle benchmark, never a refund benchmark."""
    env = _setup_env(monkeypatch)
    env.db.now = FIXED_NOW
    env.fleet.answers["/v1/settle"] = (200, ZERO_REAP)
    typed_store = gateway.typed_billing_store(env.store)
    assert typed_store is not None
    gen = env.sample_generation()
    refund_sample = ProviderBenchmarkSample.from_provider_error(
        model=SimpleNamespace(id=env.auth.model_id),
        provider_name=env.auth.provider,
        input_tokens=90,
        elapsed_seconds=0.5,
        streamed=False,
        usage_type=UsageType.CREDITS,
        error_status=502,
        error_type="provider_error",
        region=env.auth.region,
        provider=env.auth.provider,
        workspace_id=env.auth.workspace_id,
    )
    if via == "route":
        intent = _older_outbox_row(env.auth, env.older_body, cost=306)
        gateway._settle_leased_authorization(
            env.auth,
            settings=env.cfg,
            success=True,
            actual_cost=306,
            selected_usage_type="Credits",
            generation=gen,
            refund_benchmark=refund_sample,
            settle_intent=intent,
            typed_store=typed_store,
            background_tasks=None,
            customer_billing_event=True,
            generation_model_id=env.auth.model_id,
            generation_provider=env.auth.provider,
        )
    else:
        with pytest.raises(ValueError, match="no generation"):
            typed_store.typed_finalize_leased_result(
                env.auth.id,
                success=False,
                actual_microdollars=0,
                selected_usage_type=UsageType.CREDITS,
                generation=gen,
                refund_benchmark=refund_sample,
                zero_reap=True,
            )
        assert env.store.get_gateway_authorization(env.auth.id) is not None
        assert not env.db.gateway_authorizations[env.auth.id]["settled"]
        res = typed_store.typed_finalize_leased_result(
            env.auth.id,
            success=False,
            actual_microdollars=0,
            selected_usage_type=UsageType.CREDITS,
            generation=None,
            zero_reap=True,
        )
        assert res is not None
        rec = typed_store.typed_record_zero_reap_settle(
            env.auth.id, generation=gen, mark_intent=None, now=FIXED_NOW,
        )
        assert rec is not None

    benches = _benchmarks(env.db)
    assert len(benches) == 1
    assert benches[0]["status"] == "success"
    assert benches[0]["total_cost_microdollars"] == 0


def _install_callback_front_door(
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[str, tuple[int, Any]],
    *,
    on_settle: Any = None,
) -> list[str]:
    seen: list[str] = []
    fired = {"done": False}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/settle" and on_settle is not None and not fired["done"]:
            fired["done"] = True
            on_settle()
        status, body = answers[request.url.path]
        return httpx.Response(status, json=body)

    client = fd.FrontDoorClient(
        lambda _b: ("10.0.0.1:8080",),
        timeout_seconds=60.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return seen


@pytest.mark.parametrize(
    "mode",
    ["older_retry", "older_drain", "async_sync_no_intent", "async_sync_with_intent", "async_drain"],
)
def test_zero_reap_settle_first_crash_between_commits(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """A failure between the mark commit and typed_record_zero_reap_settle leaves
    the row marked with no generation, and the intent or retry finishes it."""
    env = _setup_env(monkeypatch, with_trace=True)
    env.db.now = FIXED_NOW
    aid = env.auth.id
    rid = env.auth.credit_reservation_id
    assert rid is not None
    seen = _install_callback_front_door(monkeypatch, {"/v1/settle": (200, ZERO_REAP)})
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)

    if mode in ("async_sync_with_intent", "async_drain"):
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        if mode == "async_drain":
            env.db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    calls = {"n": 0}

    def fail_once(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise DeadlineExceeded("crash between commits")
        return orig_record(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", fail_once)
        if mode in ("older_retry", "older_drain"):
            with pytest.raises(HTTPException) as caught:
                gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)
            assert caught.value.status_code == 503
        elif mode in ("async_sync_no_intent", "async_sync_with_intent"):
            with pytest.raises(HTTPException) as caught:
                call(env.pair, env.body, synchronous=True)
            assert caught.value.status_code == 503
        else:
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
            assert drained["outcomes"] == {settle_outbox_apply.ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}

    assert calls["n"] == 1
    assert seen == ["/v1/settle"]
    mid = env.store.get_gateway_authorization(aid)
    assert mid is not None and mid.settled and mid.finalization_outcome == "refunded"
    assert mid.zero_reap_at == FIXED_ISO and mid.finalized_generation_id is None
    assert env.db.reservations[rid]["settled"] is True
    assert (_generations(env.db), _activities(env.db, "ws-v1"), _benchmarks(env.db)) == ([], [], [])
    has_intent = mode != "async_sync_no_intent"
    if has_intent:
        pending = outbox.get(aid, "settle")
        assert pending is not None and pending.status == "pending"
    else:
        assert outbox.get(aid, "settle") is None

    if mode == "older_retry":
        done = gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)["data"]
        assert done["finalization_outcome"] == "refunded"
    elif mode in ("older_drain", "async_drain"):
        env.db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        env.db.settle_outbox[(aid, "settle")]["lease_owner"] = None
        env.db.settle_outbox[(aid, "settle")]["leased_until"] = None
        settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    else:
        done_res = call(env.pair, env.body, synchronous=True)
        assert done_res.status_code == 200

    assert seen == ["/v1/settle"]
    _assert_recorded_tokens(env, output_tokens=40, expect_done=has_intent)
    assert [b for b in _benchmarks(env.db) if b.get("status") == "error"] == []


@pytest.mark.parametrize(
    "mode",
    ["older", "async_sync", "drain_active_lease", "drain_expired_lease"],
)
def test_zero_reap_settle_first_stale_body_refreshed_while_asking_lease(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """When the pending intent is refreshed while a settle asks the lease, the
    zero-reap settle writes the refreshed body's records once."""
    env = _setup_env(monkeypatch, with_trace=True)
    env.db.now = FIXED_NOW
    aid = env.auth.id
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    stale_json = body_nine.model_dump_json(exclude_none=True)
    fresh_json = body_forty.model_dump_json(exclude_none=True)
    refreshed_body = {"json": fresh_json}

    if mode == "async_sync":
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        refreshed_body["json"] = env.db.settle_outbox[(aid, "settle")]["settle_body"]
        env.db.settle_outbox[(aid, "settle")]["settle_body"] = stale_json
    elif mode in ("drain_active_lease", "drain_expired_lease"):
        assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=306)) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    def refresh_intent() -> None:
        if mode == "older":
            assert outbox.enqueue(
                _older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=60,
            ) == storage_gcp_settle_outbox.ENQ_REFRESHED
        elif mode in ("async_sync", "drain_active_lease"):
            env.db.settle_outbox[(aid, "settle")]["settle_body"] = refreshed_body["json"]
        else:
            env.db.settle_outbox[(aid, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
            assert outbox.enqueue(
                _older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0,
            ) == storage_gcp_settle_outbox.ENQ_REFRESHED

    _install_callback_front_door(monkeypatch, {"/v1/settle": (200, ZERO_REAP)}, on_settle=refresh_intent)

    if mode == "older":
        data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]
        assert data["finalization_outcome"] == "refunded"
    elif mode == "async_sync":
        res = call(env.pair, env.body, synchronous=True)
        assert res.status_code == 200
    elif mode == "drain_active_lease":
        settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    else:
        first_pass = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert first_pass["outcomes"] == {settle_outbox_apply.ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
        assert (_generations(env.db), _activities(env.db, "ws-v1"), _benchmarks(env.db)) == ([], [], [])
        env.db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)
    assert [b for b in _benchmarks(env.db) if b.get("status") == "error"] == []


@pytest.mark.parametrize("case", ["settle", "refund", "zero_reap", "snapshot_reap"])
def test_sync_async_v1_leased_terminal_starts_retention_without_intent(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """A fresh synchronous async-v1 leased terminal with no outbox row sets
    terminal_at on both the authorization and the reservation."""
    env = _setup_env(monkeypatch)
    aid = env.auth.id
    rid = env.auth.credit_reservation_id
    assert rid is not None
    body = _async_refund_body(env) if case == "refund" else env.body
    if case == "settle":
        env.fleet.answers["/v1/settle"] = (200, {"Status": "won", "Kind": "settle", "Charge": 306})
    elif case == "refund":
        env.fleet.answers["/v1/refund"] = (200, {"Status": "won", "Kind": "refund", "Charge": 0})
    elif case == "zero_reap":
        env.fleet.answers["/v1/settle"] = (200, ZERO_REAP)
    else:
        assert env.auth.endpoint_id is not None
        env.fleet.answers["/v1/settle"] = (200, _reaped(55, env.auth.endpoint_id))

    res = call(env.pair, body, synchronous=True)
    assert res.status_code == 200
    assert [k for k in env.db.settle_outbox if k[0] == aid] == []
    assert env.db.gateway_authorizations[aid]["terminal_at"] is not None
    assert env.db.reservations[rid]["terminal_at"] is not None


def test_sync_async_v1_leased_terminal_defers_retention_while_sibling_intent_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guarded retention statement leaves terminal_at unset while an intent
    of the row's is still unfinished."""
    env = _setup_env(monkeypatch)
    aid = env.auth.id
    rid = env.auth.credit_reservation_id
    assert rid is not None
    assert call(env.pair, _async_refund_body(env), synchronous=False).status_code == 202
    env.fleet.answers["/v1/settle"] = (200, {"Status": "won", "Kind": "settle", "Charge": 306})
    res = call(env.pair, env.body, synchronous=True)
    assert res.status_code == 200
    assert env.db.gateway_authorizations[aid]["terminal_at"] is None
    assert env.db.reservations[rid]["terminal_at"] is None
