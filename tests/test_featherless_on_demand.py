"""Featherless community inventory is a lookup, never an automatic pool."""

import httpx
import pytest
from fastapi import HTTPException

from tests.test_gateway_fallback_billing import _client_and_key
from trusted_router import featherless_on_demand as demand
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, request_model
from trusted_router.probed_routes import FEATHERLESS_MONITORED, rotation_candidates

NAME = "Example/Chat-v1.2"
MID = "featherless/" + NAME
ENDPOINT = MID + "@featherless/prepaid"
SOURCE = {
    "id": NAME, "status": "active", "tasks": ["text-generation"], "is_gated": False,
    "context_length": 8192, "features": {"tool_use": True},
    "pricing": {"prompt": "0.000001", "completion": "0.000002", "input": 1, "output": 2},
}


@pytest.fixture
def inventory(monkeypatch):
    calls = []

    def fetch(native, *, discovery):
        calls.append((native, discovery))
        return SOURCE

    monkeypatch.setattr(demand, "_fetch", fetch)
    return calls


@pytest.mark.parametrize("patch", [
    {"tasks": ["embedding"]}, {"status": "paused"}, {"available_on_current_plan": False}, {"is_gated": True}, {"features": {"audio_output": True}},
    {"id": "Example/../bad"}, {"id": "Example/embedding-1"}, {"context_length": 0},
    {"pricing": None}, {"pricing": {"input": 1, "output": 2}},
    {"pricing": {**SOURCE["pricing"], "input": 2}},
    {"pricing": {**SOURCE["pricing"], "request": "0.003"}},
    {"pricing": {**SOURCE["pricing"], "prompt": "nan"}},
])
def test_require_known_rates_and_access(patch):
    assert demand._parse(NAME, {**SOURCE, **patch}) is None


def test_inventory_is_exact_and_not_enumerated(inventory):
    assert MID not in MODELS and ENDPOINT not in MODEL_ENDPOINTS
    with demand.quoted(MID) as endpoint:
        assert endpoint.upstream_id == NAME
        assert request_model(MID).id == MID
    assert request_model(MID) is None
    for name in (MID.lower(), MID + ":floor", MID + "/bad", MID + "@other/prepaid"):
        with demand.quoted(name) as endpoint:
            assert endpoint is None
    for include in (True, False):
        pool = rotation_candidates(include_task_input=include)
        assert set(pool.get("featherless", [])) <= FEATHERLESS_MONITORED
    client, _ = _client_and_key()
    result = client.get("/v1/models", params={"featherless": NAME, "include": "endpoints"})
    assert result.status_code == 200, result.text[:300]
    row, = result.json()["data"]
    assert row["id"] == MID
    assert row["trustedrouter"]["on_demand"] is True
    assert float(row["pricing"]["prompt"]) == 0.000001055
    assert float(row["pricing"]["completion"]) == 0.00000211
    assert client.get("/v1/models", params={"featherless": NAME.lower()}).json()["data"] == []
    assert MID not in {r["id"] for r in client.get("/v1/models").json()["data"]}


def test_holds_do_not_fetch(inventory, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(demand, "provider_route_reviewed_hold", lambda *args: True)
        assert demand._quote(MID, discovery=False) is None
    monkeypatch.setattr(demand, "_regular", lambda: {NAME: "test/blocked"})
    assert demand._quote(MID, discovery=False) is None
    assert not inventory


def test_detail_lookup_is_bounded_and_has_no_credentials(monkeypatch):
    def stream(method, url, **kwargs):
        assert method == "GET"
        assert url == "https://api.featherless.ai/v1/models/Example%2FChat-v1.2"
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        assert set(kwargs["headers"]) == {"Accept", "Accept-Encoding"}
        assert 0 < kwargs["timeout"] <= 3
        raise httpx.ReadTimeout("unavailable")

    monkeypatch.setattr(httpx, "stream", stream)
    with pytest.raises(HTTPException) as exc:
        demand._fetch(NAME, discovery=False)
    assert exc.value.status_code == 503


def test_gateway_pin_replay_and_settlement(inventory):
    client, key = _client_and_key()
    body = {
        "api_key_hash": key["hash"], "model": MID, "route_type": "chat.completions",
        "estimated_input_tokens": 1000, "max_output_tokens": 1000,
        "provider": {"only": ["featherless"], "allow_fallbacks": False},
        "idempotency_key": "on-demand-chat",
    }
    url = "/v1/internal/gateway/authorize"
    for i, patch in enumerate((
        {"provider": {"only": ["openai"]}}, {"provider": {"ignore": ["featherless"]}},
        {"provider": {"min_privacy": "confidential"}}, {"provider": {"usage": "byok"}},
        {"route_type": "decide"}, {"model": MID + ":nitro"}, {"models": ["other/model"]},
        {"model": "featherless/Unknown/Name"}, {"model": "featherless/Example/../bad"},
    )):
        response = client.post(url, json={**body, **patch, "idempotency_key": f"invalid-{i}"})
        assert response.status_code == 400, (patch, response.text[:400])
    inventory.clear()
    authorize = client.post(url, json=body)
    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["estimated_cost_microdollars"] == 3165
    assert data["usage_type"] == "Credits"
    route, = data["route_candidates"]
    assert route["provider"] == "featherless" and route["upstream_model"] == NAME
    assert route["model"] == MID
    assert inventory == [(NAME, False)]
    replay = client.post(url, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["authorization_id"] == data["authorization_id"]
    settled = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": data["authorization_id"], "actual_input_tokens": 1000,
        "actual_output_tokens": 100, "route_type": "chat.completions",
        "selected_endpoint_id": ENDPOINT, "request_id": "on-demand-chat", "elapsed_seconds": 1,
    })
    assert settled.status_code == 200, settled.text
    assert settled.json()["data"]["cost_microdollars"] == 1266
    assert inventory == [(NAME, False)]
