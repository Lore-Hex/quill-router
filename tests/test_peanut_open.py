"""Compare the signed inline Peanut offer with the normal committed heartbeat."""

import hashlib
import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from tests.fakes.spanner import _ParamTypes, make_fake_store
from tests.test_stage_d_heartbeat import _boot, _request
from trusted_router.config import Settings
from trusted_router.gateway_boot import boot_auth_digest
from trusted_router.provider_contracts import PEANUT_ENDPOINT, PEANUT_ID
from trusted_router.receipt_keys import b64url_encode
from trusted_router.routes.internal import gateway
from trusted_router.schemas import (
    GatewayAuthorizeRequest,
    GatewayHeartbeatRequest,
    GatewaySettleRequest,
)
from trusted_router.services.shape_counts import Compared
from trusted_router.storage import configure_store
from trusted_router.storage_gcp_authorize import reap_expired_reservations_result
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_models import CreditAccount, Workspace


def fixture(balance=1_000_000, *, native=None):
    store, db = native if native is not None else make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="peanut-test", name="Peanut", owner_user_id="owner")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    row = {
        "workspace_id": workspace.id, "shard": 0, "total_credits": balance,
        "total_usage": 0, "reserved": 0, "source_updated_at": None, "updated_at": None,
    }
    if native is None:
        db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = row
    else:
        with db.batch() as batch:
            batch.insert_or_update(CREDIT_BALANCE_TABLE, columns=tuple(row)[:5], values=[tuple(row.values())[:5]])
    _, key = store.api_keys.create(
        workspace_id=workspace.id, name="test", creator_user_id="owner", limit_microdollars=1_000_000,
    )
    signer, boot = _boot("peanut-test", "sha256:" + "11" * 32)
    store.observe_gateway_boot(replace(boot, declares_usage_heartbeat=True))
    configure_store(store)
    settings = Settings(environment="test", stage_d_eligibility_enabled=True, stage_d_pilot_workspace_ids=workspace.id,
                        spend_lease_accepted_gcp_image_digests=boot.image_digest)
    started = time.time_ns() // 1_000_000
    base = dict(api_key_lookup_hash=key.lookup_hash, model=PEANUT_ID, region="us-central1",
                estimated_input_tokens=13, max_output_tokens=256, stream=True, route_type="chat.completions",
                provider={"only": ["hixtube"], "usage": "credits", "allow_fallbacks": False,
                          "min_privacy": "trusted", "data_collection": "deny"},
                invocation_nonce="a" * 32, idempotency_key="test", peanut_open_ms=started)

    def call(path, values, *, mismatched=False):
        path = "/v1/internal/gateway/" + path
        raw = json.dumps(values, separators=(",", ":")).encode()
        sig = signer.sign(boot_auth_digest("POST", path, raw + (b" " if mismatched else b"")))
        req = _request(f"kid={boot.kid},sig={b64url_encode(sig)}", path=path)
        if path.endswith("authorize"):
            body = GatewayAuthorizeRequest.model_validate_json(raw)
            return gateway._authorize_gateway_sync(req, body, settings, raw), raw
        if path.endswith("settle"):
            final = GatewaySettleRequest.model_validate_json(raw)
            return gateway._settle_gateway_with_admission_sync(final, settings=settings, _boot_auth=(req, raw)), raw
        beat = GatewayHeartbeatRequest.model_validate_json(raw)
        return gateway._heartbeat_gateway_sync(req, beat, settings, raw, Compared()), raw

    return store, db, base, call


@pytest.mark.parametrize("combined", [False, True])
def test_open_and_continue(combined):
    store, db, body, call = fixture()
    started = body["peanut_open_ms"]
    if not combined:
        del body["peanut_open_ms"]
    reply, raw = call("authorize", body)
    auth = reply["data"]
    aid = auth["authorization_id"]
    assert auth["stage_d"]["eligible"], auth["stage_d"]["reason"]
    record = db.gateway_authorizations[aid]
    assert record["heartbeat_seq"] == int(combined)
    assert bool(reply.get("peanut_open_v1")) == combined
    usage = dict(input_tokens=13, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                 price_tier_input_tokens=0, reasoning_tokens=0)
    beat = dict(authorization_id=aid, selected_endpoint_id=PEANUT_ENDPOINT, started_at_ms=started,
                seq=1, usage=usage, stream=True, elapsed_ms=0)
    first, _ = call("heartbeat", beat)
    assert first["accepted"] and first["seq"] == 1 and first["running_micro"] == 1
    if combined:
        assert auth["invocation_nonce"] == body["invocation_nonce"]
        assert reply["peanut_open_v1"] == dict(
            first, authorization_id=aid, selected_endpoint_id=PEANUT_ENDPOINT,
            started_at_ms=started, usage=usage, invocation_nonce=body["invocation_nonce"],
            request_sha256=hashlib.sha256(raw).hexdigest(),
        )
    stored = store.get_gateway_authorization(aid)
    assert (stored.started_at is None) == combined
    assert json.loads(stored.delivered_usage) == usage
    assert stored.selected_endpoint_id == PEANUT_ENDPOINT
    assert stored.heartbeat_hash == hashlib.sha256(
        json.dumps(beat, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    # A lost authorize reply never earns a second hold or a second opening.
    replay, _ = call("authorize", {**body, "peanut_open_ms": started + 1})
    assert replay["data"]["idempotent_replay"] and replay["data"]["authorization_id"] == aid
    assert "peanut_open_v1" not in replay and len(db.gateway_authorizations) == 1
    with pytest.raises(HTTPException):
        call("heartbeat", dict(beat, elapsed_ms=99))
    second, _ = call("heartbeat", dict(beat, seq=2, usage=dict(usage, output_tokens=100)))
    assert second["accepted"] and second["seq"] == 2 and second["running_micro"] == 1
    assert store.get_gateway_authorization(aid).started_at is not None


@pytest.mark.parametrize("changes", [
    {"invocation_nonce": None}, {"peanut_open_ms": 1},
    {"stream": False}, {"peanut_open_ms": None},
])
def test_no_prebooked_usage(changes):
    _, db, body, call = fixture()
    reply, _ = call("authorize", {**body, **changes})
    stored = db.gateway_authorizations[reply["data"]["authorization_id"]]
    assert "peanut_open_v1" not in reply
    assert not stored["heartbeat_seq"] and not stored["started_at"] and stored["delivered_usage"] is None


def test_offer_not_signed():
    _, db, body, call = fixture()
    reply, _ = call("authorize", body, mismatched=True)
    assert "peanut_open_v1" not in reply
    assert not db.gateway_authorizations[reply["data"]["authorization_id"]]["heartbeat_seq"]


@pytest.mark.parametrize("stale", [False, True])
def test_report_committed_opening_not_offer(stale, caplog):
    _, _, body, call = fixture()
    if stale:
        body["peanut_open_ms"] = 1
    with caplog.at_level("INFO"):
        reply, _ = call("authorize", body)
    path = "separate" if stale else "combined"
    assert [m for m in caplog.messages if m.startswith("peanut.opening")] == [
        f"peanut.opening path={path}"
    ]
    assert ("peanut_open_v1" in reply) == (not stale)


def test_first_continuation_requires_the_original_opening_time():
    store, db, body, call = fixture()
    reply, _ = call("authorize", body)
    proof = reply["peanut_open_v1"]
    aid = proof["authorization_id"]
    with pytest.raises(HTTPException):
        call("heartbeat", dict(authorization_id=aid, selected_endpoint_id=PEANUT_ENDPOINT,
                               started_at_ms=body["peanut_open_ms"] + 1, seq=2, stream=True,
                               elapsed_ms=12, usage=dict(proof["usage"], output_tokens=2)))
    record = store.get_gateway_authorization(aid)
    assert record.heartbeat_seq == 1 and record.started_at is None
    assert balance_state(db) == (proof["cap_micro"], 0)


def test_refused_hold_never_opens():
    _, db, body, call = fixture(0)
    with pytest.raises(HTTPException) as error:
        call("authorize", body)
    assert error.value.status_code == 402 and not db.gateway_authorizations


def balance_state(db):
    credits = db.typed[CREDIT_BALANCE_TABLE][("peanut-test", 0)]
    return credits["reserved"], credits["total_usage"]


@pytest.mark.parametrize("combined", [False, True])
def test_peanut_fresh_hold_round_trips(combined):
    _, db, body, call = fixture()
    if not combined:
        del body["peanut_open_ms"]
    reads, batches = db.transaction_execute_sql_calls, db.transaction_batch_update_calls
    reply, _ = call("authorize", body)
    assert ("peanut_open_v1" in reply) == combined
    assert db.transaction_batch_update_calls - batches == 1
    assert db.transaction_execute_sql_calls - reads == (0 if combined else 1)


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("exhausted", [None, "workspace", "key"])
def test_peanut_replay_precedes_counter_refusals(combined, exhausted):
    _, db, body, call = fixture()
    if not combined:
        del body["peanut_open_ms"]
    first, _ = call("authorize", body)
    held = balance_state(db)
    assert held[0] > 0 and held[1] == 0
    key_row, = db.typed["tr_key_limit"].values()
    key_held = key_row["reserved"]
    assert key_held > 0
    if exhausted == "workspace":
        db.typed[CREDIT_BALANCE_TABLE][("peanut-test", 0)]["total_credits"] = held[0]
    elif exhausted == "key":
        key_row["limit_micro"] = key_held
    replay, _ = call("authorize", body)
    assert replay["data"]["idempotent_replay"]
    assert replay["data"]["authorization_id"] == first["data"]["authorization_id"]
    assert "peanut_open_v1" not in replay
    with pytest.raises(HTTPException) as conflict:
        call("authorize", dict(body, max_output_tokens=128))
    assert conflict.value.status_code == 409
    assert balance_state(db) == held and len(db.gateway_authorizations) == 1
    current_key, = db.typed["tr_key_limit"].values()
    assert current_key["reserved"] == key_held


@pytest.mark.parametrize("continued", [False, True])
def test_crash_before_or_after_confirmed_delivery(continued):
    _, db, body, call = fixture()
    reply, _ = call("authorize", body)
    proof = reply["peanut_open_v1"]
    assert balance_state(db) == (proof["cap_micro"], 0)
    if continued:
        call("heartbeat", dict(authorization_id=proof["authorization_id"], selected_endpoint_id=PEANUT_ENDPOINT,
                               started_at_ms=body["peanut_open_ms"], seq=2, stream=True, elapsed_ms=10,
                               usage=dict(proof["usage"], output_tokens=100)))
    result = reap_expired_reservations_result(
        db, _ParamTypes, now=datetime.now(UTC) + timedelta(hours=3), snapshot_booking_enabled=True,
    )
    assert result.refunded == int(not continued)
    assert result.snapshot_bookings == int(continued)
    assert balance_state(db) == (0, int(continued))


def test_short_stream_cost_equal_with_or_without_offer():
    def run(inline):
        _, db, body, call = fixture()
        started = body["peanut_open_ms"]
        if not inline:
            del body["peanut_open_ms"]
        reply, _ = call("authorize", body)
        aid = reply["data"]["authorization_id"]
        if not inline:
            call("heartbeat", dict(authorization_id=aid, selected_endpoint_id=PEANUT_ENDPOINT,
                                   started_at_ms=started, seq=1, stream=True, elapsed_ms=5,
                                   usage=dict(input_tokens=13, output_tokens=0)))
        terminal = dict(authorization_id=aid, selected_endpoint=PEANUT_ENDPOINT, streamed=True,
                        actual_input_tokens=13, actual_output_tokens=16, finish_reason="stop")
        call("settle", terminal)
        result = balance_state(db)
        call("settle", terminal)
        assert balance_state(db) == result
        return result

    assert run(False) == run(True) == (0, 1)
