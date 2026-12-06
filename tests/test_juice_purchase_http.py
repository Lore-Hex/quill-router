from dataclasses import replace

import pytest

from trusted_router import design_billing as design
from trusted_router.catalog import MODELS
from trusted_router.storage import STORE


@pytest.fixture
def checkout(client, user_headers, monkeypatch):
    monkeypatch.setenv("TR_JUICE_DESIGNS_ENABLED", "1")
    monkeypatch.setitem(MODELS, design.MODEL, replace(MODELS[design.MODEL], internal_only=False))
    path = "/v1/internal/gateway"

    def key():
        resp = client.post("/v1/keys", headers=user_headers, json={"name": "design test"})
        return STORE.get_key_by_hash(resp.json()["data"]["hash"])

    buyer, other = key(), key()
    STORE.credit_workspace_once(buyer.workspace_id, 20_000_000, "design-test-only")
    lookup = {"api_key_lookup_hash": buyer.lookup_hash}
    order = {
        **lookup,
        "model": design.MODEL,
        "route_type": design.ROUTE,
        "estimated_input_tokens": 0,
        "max_output_tokens": 1,
        "idempotency_key": "design-one",
        "request_fingerprint": "b" * 64,
    }

    def post(part, doc):
        return client.post(path + part, json=doc)

    return post, order, buyer, other


def test_purchase_receipt_replay_and_ledger(checkout):
    post, order, buyer, other = checkout
    lookup = {"api_key_lookup_hash": buyer.lookup_hash}
    response = post("/authorize", order)
    assert response.status_code == 200, response.text
    auth = response.json()["data"]
    assert (
        auth["estimated_cost_microdollars"]
        == auth["additional_cost_reservation_microdollars"]
        == design.JUICE_V1.hold
    )
    body = {"authorization_id": auth["authorization_id"], **lookup}
    prepared = post("/designs/prepare", body)
    assert prepared.status_code == 200, prepared.text
    job = prepared.json()["data"]["id"]
    assert prepared.json()["data"]["created"]
    assert not post("/designs/prepare", body).json()["data"]["created"]
    assert (
        post(f"/designs/{job}/lookup", {"api_key_lookup_hash": other.lookup_hash}).status_code
        == 404
    )
    settlement = {
        "authorization_id": auth["authorization_id"],
        "route_type": design.ROUTE,
        "selected_endpoint": design.ENDPOINT,
        "actual_input_tokens": 894,
        "actual_output_tokens": 1200,
        "request_id": job,
        "elapsed_seconds": 1,
    }
    assert post("/settle", settlement).status_code == 409
    receipt = {
        "object": "generation",
        "model": "juice-1",
        "id": "gen_one",
        "status": "completed",
        "client_user_id": job,
        "external_reference": job,
        "usage": {"prompt_tokens": 894, "completion_tokens": 1200, "images_generated": 1},
    }
    observed = post(f"/designs/{job}/receipt", receipt)
    assert observed.status_code == 200, observed.text
    assert observed.json()["data"]["status"] == "settle_due"
    for _ in range(2):
        paid = post("/settle", settlement)
        assert paid.status_code == 200, paid.text
        assert paid.json()["data"]["cost_microdollars"] == 527_526
    stored = post(f"/designs/{job}/lookup", lookup)
    assert stored.json()["data"]["status"] == "completed", stored.text
    assert (
        STORE.get_gateway_authorization(auth["authorization_id"]).finalized_cost_microdollars
        == 527_526
    )


def test_only_confirmed_rejection_refunds_once(checkout):
    post, order, buyer, _ = checkout
    auth = post("/authorize", order).json()["data"]["authorization_id"]
    body = {"authorization_id": auth, "api_key_lookup_hash": buyer.lookup_hash}
    job = post("/designs/prepare", body).json()["data"]["id"]
    refund = {"authorization_id": auth, "selected_model": design.MODEL,
              "selected_endpoint": design.ENDPOINT, "route_type": design.ROUTE,
              "elapsed_seconds": 0.001, "error_type": "design_provider_rejected", "error_status": 502}
    assert post("/refund", refund).status_code == 409
    assert not STORE.get_gateway_authorization(auth).settled
    assert post(f"/designs/{job}/rejected", {}).json()["data"]["status"] == "refund_due"
    for _ in range(2):
        result = post("/refund", refund)
        assert result.status_code == 200, result.text
    settled = STORE.get_gateway_authorization(auth)
    assert settled.settled and settled.finalization_outcome == "refunded"
    assert settled.finalized_cost_microdollars == 0
    assert post(f"/designs/{job}/lookup", {"api_key_lookup_hash": buyer.lookup_hash}).json()["data"]["status"] == "failed"


def test_disabled_route_cannot_reserve(checkout, monkeypatch):
    post, order, buyer, _ = checkout
    monkeypatch.delenv("TR_JUICE_DESIGNS_ENABLED")
    assert post("/authorize", order).status_code == 400
    assert STORE.get_gateway_authorization_by_idempotency_key(
        buyer.workspace_id, buyer.hash, order["idempotency_key"]
    ) is None
