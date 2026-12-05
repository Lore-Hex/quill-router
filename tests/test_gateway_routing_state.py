import logging

from tests.test_gateway_fallback_billing import _client_and_key
from trusted_router.routes.internal import gateway
from trusted_router.routing_state import RoutingState
from trusted_router.schemas import GatewayAuthorizeRequest, GatewaySettleRequest


def test_gateway_settlement_affinity_performance_and_hard_filters(monkeypatch):
    state = RoutingState()
    monkeypatch.setattr(gateway, "ROUTING_STATE", state)
    client, key = _client_and_key()
    body = {
        "api_key_hash": key["hash"],
        "model": "google/gemma-4-31b-it",
        "route_type": "chat.completions",
        "region": "us-central1",
        "estimated_input_tokens": 10,
        "max_output_tokens": 10,
        "cache_affinity_key": "a" * 64,
        "cache_affinity_explicit": True,
    }

    def authorize(**overrides):
        response = client.post("/v1/internal/gateway/authorize", json={**body, **overrides})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    original = authorize()
    alternate = next(
        route for route in original["route_candidates"] if route["provider"] != original["provider"]
    )
    response = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": original["authorization_id"],
            "selected_endpoint": alternate["endpoint_id"],
            "actual_input_tokens": 10,
            "actual_output_tokens": 10,
            "route_type": "chat.completions",
            "streamed": True,
            "first_token_seconds": 0.5,
            "elapsed_seconds": 1,
            "cache_affinity_key": "a" * 64,
            "cache_affinity_explicit": True,
        },
    )
    assert response.status_code == 200, response.text
    assert state.session_count == 1
    assert authorize()["endpoint_id"] == alternate["endpoint_id"]
    assert authorize(cache_affinity_key="b" * 64)["endpoint_id"] == original["endpoint_id"]
    assert authorize(provider={"only": [original["provider"]]})["provider"] == original["provider"]
    assert authorize(provider={"order": [original["provider"]]})["provider"] == original["provider"]
    assert (
        authorize(cache_affinity_key=None, provider={"preferred_max_latency": 1})["endpoint_id"]
        == alternate["endpoint_id"]
    )


def test_authorize_logs_affinity_outcome_and_no_identifiers(monkeypatch, caplog):
    state = RoutingState()
    monkeypatch.setattr(gateway, "ROUTING_STATE", state)
    caplog.set_level(logging.INFO, logger=gateway.logger.name)
    client, key = _client_and_key()
    body = {
        "api_key_hash": key["hash"],
        "model": "google/gemma-4-31b-it",
        "route_type": "chat.completions",
        "region": "us-central1",
        "estimated_input_tokens": 10,
        "max_output_tokens": 10,
        "cache_affinity_key": "a" * 64,
        "cache_affinity_explicit": True,
    }

    def authorize(**overrides):
        caplog.clear()
        response = client.post("/v1/internal/gateway/authorize", json={**body, **overrides})
        assert response.status_code == 200, response.text
        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("gateway.authorize_affinity ")
        ]
        assert len(lines) == 1, lines
        assert lines[0].endswith(" region=us-central1")
        for record in caplog.records:
            assert "a" * 64 not in record.getMessage()
        assert key["hash"] not in lines[0]
        return response.json()["data"], lines[0].split()[1]

    def settle(authorization, endpoint_id):
        response = client.post(
            "/v1/internal/gateway/settle",
            json={
                "authorization_id": authorization["authorization_id"],
                "selected_endpoint": endpoint_id,
                "actual_input_tokens": 10,
                "actual_output_tokens": 10,
                "route_type": "chat.completions",
                "cache_affinity_key": "a" * 64,
                "cache_affinity_explicit": True,
            },
        )
        assert response.status_code == 200, response.text

    original, affinity = authorize()
    assert affinity == "affinity=cold"
    alternate = next(
        route for route in original["route_candidates"] if route["provider"] != original["provider"]
    )
    settle(original, alternate["endpoint_id"])
    promoted, affinity = authorize()
    assert affinity == "affinity=warm_promoted"
    assert promoted["endpoint_id"] == alternate["endpoint_id"]
    settle(promoted, original["endpoint_id"])
    same, affinity = authorize()
    assert affinity == "affinity=warm_same"
    assert same["endpoint_id"] == original["endpoint_id"]
    assert authorize(cache_affinity_key=None)[1] == "affinity=none"
    assert authorize(provider={"order": [original["provider"]]})[1] == "affinity=none"


def test_routing_hints_are_excluded_from_durable_payloads():
    for schema, required in (
        (GatewayAuthorizeRequest, {"model": "test/model", "api_key_hash": "key"}),
        (GatewaySettleRequest, {"authorization_id": "authorization"}),
    ):
        body = schema(**required, cache_affinity_key="a" * 64, cache_affinity_explicit=True)
        assert "cache_affinity_key" not in body.model_dump()
        assert "cache_affinity_explicit" not in body.model_dump()


def test_failed_request_does_not_seed_affinity(monkeypatch):
    state = RoutingState()
    monkeypatch.setattr(gateway, "ROUTING_STATE", state)
    client, key = _client_and_key()
    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "google/gemma-4-31b-it",
            "estimated_input_tokens": 10,
            "max_output_tokens": 10,
            "cache_affinity_key": "a" * 64,
            "cache_affinity_explicit": True,
        },
    )
    assert response.status_code == 200, response.text
    response = client.post(
        "/v1/internal/gateway/refund",
        json={
            "authorization_id": response.json()["data"]["authorization_id"],
            "error_status": 503,
            "error_type": "provider_error",
        },
    )
    assert response.status_code == 200, response.text
    assert state.session_count == 0


def test_performance_preferences_fail_explicitly_for_unmeasured_endpoints():
    client, key = _client_and_key()
    for route_type in ("images", "videos", "embeddings", "decide", "batch"):
        response = client.post("/v1/internal/gateway/authorize", json={
            "api_key_hash": key["hash"], "model": "google/gemma-4-31b-it",
            "route_type": route_type, "provider": {"preferred_max_latency": 2},
        })
        assert response.status_code == 501, response.text
        assert response.json()["error"]["type"] == "not_supported_in_alpha"


def test_implicit_cache_write_seeds_affinity_like_a_read(monkeypatch):
    from trusted_router.catalog import endpoint_for_id

    state = RoutingState()
    monkeypatch.setattr(gateway, "ROUTING_STATE", state)
    client, key = _client_and_key()
    body = {
        "api_key_hash": key["hash"],
        "model": "google/gemma-4-31b-it",
        "route_type": "chat.completions",
        "region": "us-central1",
        "estimated_input_tokens": 10,
        "max_output_tokens": 10,
        "cache_affinity_key": "c" * 64,
        "cache_affinity_explicit": False,
    }

    def discounted(endpoint_id: str) -> bool:
        endpoint = endpoint_for_id(endpoint_id)
        return endpoint is not None and any(
            tier.prompt_cached_price_microdollars_per_million_tokens is not None
            and tier.prompt_cached_price_microdollars_per_million_tokens
            < tier.prompt_price_microdollars_per_million_tokens
            for tier in endpoint.price_tiers
        )

    def settle(*, want_discounted: bool = True, **cache_counts: int) -> None:
        response = client.post("/v1/internal/gateway/authorize", json=body)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        selected = next(
            (
                route["endpoint_id"]
                for route in data["route_candidates"]
                if discounted(route["endpoint_id"]) == want_discounted
            ),
            None,
        )
        assert selected is not None, "fixture model needs both discounted and full-price routes"
        response = client.post(
            "/v1/internal/gateway/settle",
            json={
                "authorization_id": data["authorization_id"],
                "selected_endpoint": selected,
                "actual_input_tokens": 10,
                "actual_output_tokens": 10,
                "route_type": "chat.completions",
                "streamed": False,
                "cache_affinity_key": "c" * 64,
                "cache_affinity_explicit": False,
                **cache_counts,
            },
        )
        assert response.status_code == 200, response.text

    settle()
    assert state.session_count == 0
    # A write on a route that bills cache reads at full price is not a reason to pin.
    settle(want_discounted=False, cache_creation_input_tokens=8)
    assert state.session_count == 0
    settle(cache_creation_input_tokens=8)
    assert state.session_count == 1
