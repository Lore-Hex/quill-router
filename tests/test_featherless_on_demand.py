"""Featherless community inventory is a lookup, never an automatic pool."""

from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import HTTPException

from tests.provider_holds import manifest_rows, row_taken_down_by_refresh
from tests.test_gateway_fallback_billing import _client_and_key
from trusted_router import featherless_on_demand as demand
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, request_model
from trusted_router.probed_routes import FEATHERLESS_MONITORED, rotation_candidates

NAME = "Example/Chat-v1.2"
MID = "featherless/" + NAME
ENDPOINT = MID + "@featherless/prepaid"
SOURCE = {
    "available_on_current_plan": True,
    "id": NAME, "status": "active", "tasks": ["text-generation"], "is_gated": False,
    "context_length": 8192, "features": {"tool_use": True},
    "pricing": {"prompt": "0.000001", "completion": "0.000002", "input": 1, "output": 2},
}


@pytest.fixture
def inventory(monkeypatch):
    demand._preview.cache_clear()
    calls = []

    def fetch(native, *, discovery):
        calls.append((native, discovery))
        return SOURCE

    monkeypatch.setattr(demand, "_fetch", fetch)
    yield calls
    demand._preview.cache_clear()


def test_public_detail_requires_plan_evidence_and_known_rates(monkeypatch):
    name = "HuggingFaceH4/zephyr-7b-beta"
    monkeypatch.setattr(demand, "directory", lambda: ("2026-12-13", {name: name.casefold()}))
    public = {k: v for k, v in SOURCE.items() if k != "available_on_current_plan"}
    assert demand._parse(NAME, public) is None
    public.update(id=name, pricing={**SOURCE["pricing"], "request": None, "cache_read": None})
    assert demand._parse(name, public) is not None
    for flag in (None, False):
        assert demand._parse(name, {**public, "available_on_current_plan": flag}) is None


def test_discovery_cache_does_not_replace_fresh_authorization(inventory, monkeypatch):
    now = [300]
    monkeypatch.setattr(demand, "time", type("Clock", (), {"monotonic": lambda: now[0]}))
    for discovery in (True, True, False, False):
        assert demand._quote(MID, discovery=discovery)
    now[0] += 16
    assert demand._quote(MID, discovery=True)
    assert inventory == [(NAME, True), (NAME, False), (NAME, False), (NAME, True)]


def test_slow_stream_releases_slot(monkeypatch):
    ticks = iter([0, 2, 4] * 3)
    monkeypatch.setattr(demand, "time", type("Clock", (), {"monotonic": lambda: next(ticks)}))

    def stream(*args, **kwargs):
        from contextlib import nullcontext

        return nullcontext(httpx.Response(
            200, request=httpx.Request("GET", args[1]), content=iter([b"{", b"}"]),
        ))

    monkeypatch.setattr(httpx, "stream", stream)
    for _ in range(3):
        with pytest.raises(HTTPException) as exc:
            demand._fetch(NAME, discovery=True)
        assert exc.value.status_code == 503
        assert "exceeded deadline" in str(exc.value.__cause__)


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
        assert set() < set(pool.get("featherless", [])) <= FEATHERLESS_MONITORED
    # The hourly refresh may have one of them down on its own.
    assert FEATHERLESS_MONITORED <= {
        ep.model_id for ep in MODEL_ENDPOINTS.values()
        if ep.provider == "featherless" and ep.usage_type == "Credits"
    } | {row["id"] for row in manifest_rows("featherless") if row_taken_down_by_refresh(row)}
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


def _register_curated(monkeypatch):
    canonical = "example/curated"
    endpoint = demand._endpoint(
        canonical, 1055000, 2110000, 263750, context=8192, limit=512, tools=True,
    )
    endpoint = replace(endpoint, upstream_id=NAME, supported_parameters=("tools", "max_tokens"))
    monkeypatch.setattr(demand, "_regular", lambda: {NAME: canonical})
    monkeypatch.setitem(MODELS, canonical, demand.as_model(endpoint))
    monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)
    return endpoint


def test_curated_must_be_current_single_tier_chat(monkeypatch, inventory):
    endpoint = _register_curated(monkeypatch)
    mid = endpoint.model_id
    at = datetime(2026, 12, 1, tzinfo=UTC)
    calls = []

    def effective(row, *, at):
        calls.append(at)
        return replace(row, price_tiers=row.price_tiers * 2)

    monkeypatch.setattr(demand, "effective_endpoint", effective)
    assert demand._quote(MID, discovery=False, at=at) is None
    assert calls == [at]
    monkeypatch.setitem(MODELS, mid, replace(MODELS[mid], supports_chat=False))
    assert demand._quote(MID, discovery=True) is None
    assert calls == [at] and not inventory


@pytest.mark.parametrize("kind", ["ordinary", "cached", "curated"])
def test_gateway_pin_replay_and_settlement(inventory, monkeypatch, kind):
    client, key = _client_and_key()
    if kind == "curated":
        curated = _register_curated(monkeypatch)
        assert client.get("/v1/models", params={"featherless": NAME}).json()["data"][0]["id"] == MID
    if kind == "cached":
        monkeypatch.setitem(SOURCE["pricing"], "input_cache_read", "0.00000025")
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
        {"model": "featherless/Example/../bad"},
    )):
        response = client.post(url, json={**body, **patch, "idempotency_key": f"invalid-{i}"})
        assert response.status_code == 400, (patch, response.text[:400])
    assert not inventory
    unknown = client.post(url, json={
        **body, "model": "featherless/Unknown/Name", "idempotency_key": "unknown-name",
    })
    assert unknown.status_code == 400
    assert inventory == [("Unknown/Name", False)]
    inventory.clear()
    authorize = client.post(url, json=body)
    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["estimated_cost_microdollars"] == 3165
    assert data["usage_type"] == "Credits"
    route, = data["route_candidates"]
    assert route["provider"] == "featherless" and route["upstream_model"] == NAME
    assert route["model"] == MID
    expected_calls = [] if kind == "curated" else [(NAME, False)]
    assert inventory == expected_calls
    if kind == "curated":
        monkeypatch.delitem(MODEL_ENDPOINTS, curated.id)
    monkeypatch.setitem(SOURCE["pricing"], "prompt", "0.000008")
    replay = client.post(url, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["authorization_id"] == data["authorization_id"]
    assert replay.json()["data"]["route_candidates"] == data["route_candidates"]
    settled = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": data["authorization_id"], "actual_input_tokens": 1000,
        "cache_read_input_tokens": 0 if kind == "ordinary" else 800,
        "actual_output_tokens": 100, "route_type": "chat.completions",
        "selected_endpoint_id": ENDPOINT, "request_id": "on-demand-chat", "elapsed_seconds": 1,
    })
    assert settled.status_code == 200, settled.text
    assert settled.json()["data"]["cost_microdollars"] == (1266 if kind == "ordinary" else 633)
    assert inventory == expected_calls
