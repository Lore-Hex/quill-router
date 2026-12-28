"""Policy-only grant vs paid reservation on the same typed account."""

import hashlib

import pytest
from fastapi import HTTPException

from tests.test_peanut_open import balance_state, fixture
from trusted_router.provider_contracts import LOCAL_GATEWAY_MODELS, PEANUT_ID, WALNUT_ID

pytestmark = pytest.mark.parametrize("model", [PEANUT_ID, WALNUT_ID])


@pytest.mark.parametrize("balance", [0, 1_000_000])
def test_delivery_before_reserve_never_charges_without_a_real_hold(model, balance):
    _, db, body, call = fixture(balance, model=model, capped=False, gateway_key=True)
    native, endpoint = LOCAL_GATEWAY_MODELS[model]
    offer = dict(body, peanut_delivery_v1=True)
    reply, raw = call("authorize", offer)
    grant = reply["peanut_delivery_v1"]
    assert grant["request_sha256"] == hashlib.sha256(raw).hexdigest()
    assert grant["invocation_nonce"] == body["invocation_nonce"]
    assert (grant["model"], grant["upstream_model"], grant["endpoint_id"]) == (model, native, endpoint)
    assert grant["provider"] == "trustedrouter" and grant["usage_type"] == "Credits"
    assert "authorization_id" not in reply["data"] and "peanut_open_v1" not in reply
    assert not db.gateway_authorizations and balance_state(db) == (0, 0)
    if not balance:
        with pytest.raises(HTTPException) as error:
            call("authorize", body)
        assert error.value.status_code == 402
        assert not db.gateway_authorizations and balance_state(db) == (0, 0)
        return
    paid, _ = call("authorize", body)
    assert paid["peanut_open_v1"]["cap_micro"] == grant["estimate_micro"]
    assert paid["peanut_open_v1"]["repeat_window_ms"] == 1000
    assert paid["peanut_open_v1"]["selected_endpoint_id"] == endpoint
    terminal = dict(authorization_id=paid["data"]["authorization_id"], selected_endpoint=endpoint,
                    streamed=True, actual_input_tokens=13, actual_output_tokens=16, finish_reason="stop")
    call("settle", terminal)
    call("settle", terminal)
    assert len(db.gateway_authorizations) == 1 and balance_state(db) == (0, 1)


@pytest.mark.parametrize("capped,gateway_key,changes", [
    (True, True, {}), (False, False, {}), (False, True, {"session_id": "session"}),
    (False, True, {"tags": {"route": "test"}}),
])
def test_restricted_opening_cannot_delegate(model, capped, gateway_key, changes):
    _, db, body, call = fixture(model=model, capped=capped, gateway_key=gateway_key)
    paid, _ = call("authorize", {**body, **changes})
    assert "repeat_window_ms" not in paid["peanut_open_v1"]
    assert len(db.gateway_authorizations) == 1


@pytest.mark.parametrize("key_tags", [
    {"project": "latency"},
    {"purpose": "synthetic_monitoring", "analytics": "excluded", "spend_control": "workspace_funding_only"},
])
@pytest.mark.parametrize("capped,request_tags", [
    (False, None), (True, None), (False, {"project": "latency"}), (False, {"project": "other"}),
])
def test_key_accounting_defaults_stay_on_the_paid_opening(model, key_tags, capped, request_tags):
    store, db, body, call = fixture(model=model, capped=False, gateway_key=True)
    _, key = store.api_keys.create(
        workspace_id="peanut-test", name="tagged", creator_user_id="peanut-test-owner",
        tags=key_tags, limit_microdollars=1_000_000 if capped else None,
    )
    body["api_key_lookup_hash"] = key.lookup_hash
    if request_tags is not None:
        body["tags"] = request_tags
    first, _ = call("authorize", body)
    proof = first["peanut_open_v1"]
    auth_id = first["data"]["authorization_id"]
    assert store.get_gateway_authorization(auth_id).tags == {**key_tags, **(request_tags or {})}
    if capped or request_tags is not None:
        assert "repeat_window_ms" not in proof
    else:
        assert proof["repeat_window_ms"] == 1000
    terminal = dict(authorization_id=auth_id, selected_endpoint=LOCAL_GATEWAY_MODELS[model][1],
                    streamed=True, actual_input_tokens=13, actual_output_tokens=16, finish_reason="stop")
    call("settle", terminal)
    call("settle", terminal)
    assert balance_state(db) == (0, 1)


def test_paid_opening_delegates_only_once_and_cannot_replace_another_hold(model):
    _, db, body, call = fixture(model=model, capped=False, gateway_key=True)
    first, raw = call("authorize", body)
    proof = first["peanut_open_v1"]
    assert proof["repeat_window_ms"] == 1000
    assert proof["request_sha256"] == hashlib.sha256(raw).hexdigest()
    replay, _ = call("authorize", body)
    assert "peanut_open_v1" not in replay
    assert len(db.gateway_authorizations) == 1
    second, _ = call("authorize", dict(body, invocation_nonce="c" * 32,
                                      idempotency_key="tr-gateway-" + "d" * 32))
    assert second["data"]["authorization_id"] != first["data"]["authorization_id"]
    assert len(db.gateway_authorizations) == 2
    assert balance_state(db) == (2 * proof["cap_micro"], 0)


@pytest.mark.parametrize("changes", [
    {"stream": False}, {"idempotency_key_source": "client"}, {"idempotency_key": "caller"},
    {"peanut_open_ms": 1}, {"invocation_nonce": None},
])
def test_delivery_offer_does_not_change_ordinary_admission(model, changes):
    _, db, body, call = fixture(model=model, capped=False, gateway_key=True)
    reply, _ = call("authorize", {**body, "peanut_delivery_v1": True, **changes})
    assert "peanut_delivery_v1" not in reply
    assert reply["data"]["authorization_id"] in db.gateway_authorizations


@pytest.mark.parametrize("capped", [False, True])
def test_delivery_requires_valid_signature_and_uncapped_key(model, capped):
    _, db, body, call = fixture(0, model=model, capped=capped, gateway_key=True)
    with pytest.raises(HTTPException) as error:
        call("authorize", dict(body, peanut_delivery_v1=True), mismatched=not capped)
    assert error.value.status_code == 402 and not db.gateway_authorizations


@pytest.mark.parametrize("changes", [
    {"api_key_lookup_hash": "0" * 64}, {"provider": {"only": ["openai"], "allow_fallbacks": False}},
])
def test_delivery_rejects_wrong_key_or_route(model, changes):
    _, db, body, call = fixture(model=model, capped=False, gateway_key=True)
    with pytest.raises(HTTPException) as error:
        call("authorize", {**body, "peanut_delivery_v1": True, **changes})
    assert error.value.status_code in {400, 401, 403} and not db.gateway_authorizations


def test_without_delivery_offer_payment_still_comes_first(model):
    _, db, body, call = fixture(0, capped=False, gateway_key=True, model=model)
    with pytest.raises(HTTPException) as error:
        call("authorize", body)
    assert error.value.status_code == 402 and not db.gateway_authorizations
