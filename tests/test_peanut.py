from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from tests.test_gateway_fallback_billing import _client_and_key
from trusted_router.authorize_candidates import CandidateRequest, plan_route, resolve_candidates
from trusted_router.catalog import (
    MODEL_ENDPOINTS,
    MODELS,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    PROVIDERS,
    endpoint_meets_privacy_requirement,
    endpoints_for_model,
    model_to_openrouter_shape,
)
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.config import Settings
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.provider_contracts import (
    PEANUT_ENDPOINT,
    PEANUT_ID,
    provider_model_available_from_gateway_region,
)
from trusted_router.routing import chat_route_endpoint_candidates
from trusted_router.routing_candidates import meta_candidate_models
from trusted_router.routing_snapshot import _gateway_regions, live_requested_models


def test_peanut_single_local_trusted_route() -> None:
    ep = MODEL_ENDPOINTS[PEANUT_ENDPOINT]
    assert endpoints_for_model(PEANUT_ID) == [ep]
    assert ep.id == "hixtube/peanut@trustedrouter/prepaid"
    assert ep.upstream_id == "vertex-0.6-15m-instruct-q4-0"
    row = model_to_openrouter_shape(MODELS[PEANUT_ID])
    assert row["trustedrouter"]["privacy_tier_label"] == "Trusted"
    assert row["trustedrouter"]["provider"] == "hixtube"
    assert row["trustedrouter"]["endpoints"][0]["provider_name"] == "Hixtube"
    assert row["trustedrouter"]["endpoints"][0]["privacy_tier"] == 4
    assert row["pricing"] == {"prompt": "0.00000001", "completion": "0.00000001"}
    assert row["trustedrouter"]["published_prompt_price_microdollars_per_million_tokens"] == 10_000
    assert row["trustedrouter"]["published_completion_price_microdollars_per_million_tokens"] == 10_000
    assert row["supported_parameters"] == ["max_tokens"]
    assert ep.max_completion_tokens == 1024 and ep.context_length == 2048
    candidates = chat_route_endpoint_candidates({
        "model": PEANUT_ID,
        "provider": {"min_privacy": "trusted", "data_collection": "deny", "allow_fallbacks": False},
    }, Settings())
    assert [candidate for _, candidate in candidates] == [ep]
    for alias in ("trusted", "confidential", "zdr", "auto", "cheap", "fast"):
        assert PEANUT_ID not in {m.id for m in meta_candidate_models(f"trustedrouter/{alias}")}
    assert PEANUT_ID in {entry.id for entry in live_requested_models(Settings())}
    for request in (
        {"model": PEANUT_ID + "-2025-04-14"},
        {"model": PEANUT_ID + ":free"},
        {"model": "vertex-0.6-15m-instruct-q4-0"},
        {"models": [PEANUT_ID]},
        {"model": PEANUT_ID, "models": ["trustedrouter/auto"]},
        {"model": PEANUT_ID, "provider": {"ignore": ["hixtube"]}},
        {"model": PEANUT_ID, "provider": {"only": ["trustedrouter"]}},
        {"model": PEANUT_ID, "provider": {"only": ["hixtube"], "usage": "byok"}},
        {"model": PEANUT_ID, "provider": {"only": ["maple"]}},
        {"models": ["trustedrouter/auto", PEANUT_ID]},
    ):
        with pytest.raises(HTTPException):
            chat_route_endpoint_candidates(request, Settings())


def test_peanut_listing_and_provider_page(client) -> None:
    page = client.get("/models/hixtube/peanut")
    assert page.status_code == 200
    assert 'id="provider-hixtube"' in page.text and 'href="/providers/hixtube"' in page.text
    assert "378 ms" in page.text and "83 output tokens/s" in page.text
    assert "TrustedRouter serves this model through TrustedRouter" not in page.text
    page = client.get("/providers/hixtube")
    assert page.status_code == 200
    assert 'href="/models/hixtube/peanut"' in page.text
    assert "Trusted on Hixtube Peanut only" in page.text
    assert "Finland (EU)" not in page.text and "Bring your own Hixtube key" not in page.text
    assert "hixtube/peanut" not in client.get("/providers/trustedrouter").text
    listing = client.get("/v1/models/hixtube/peanut/endpoints")
    assert listing.status_code == 200
    [row] = listing.json()["data"]
    assert (row["provider"], row["name"]) == ("hixtube", "Hixtube")
    assert row["endpoint_id"] == PEANUT_ENDPOINT
    info = row["trustedrouter"]
    assert info["privacy_tier"] == 4 and not info["byok_available"]
    assert "Finland (EU)" not in info["inference_location"]["provider_declared_locations"]


def test_peanut_does_not_trust_the_namespace_or_other_credentials() -> None:
    ep = MODEL_ENDPOINTS[PEANUT_ENDPOINT]
    floors = (PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED)
    assert gateway_supports_floor(ep, floors)
    for bad in (
        replace(ep, id="other"), replace(ep, upstream_id=None), replace(ep, provider="hixtube"),
        replace(ep, usage_type="BYOK"), replace(ep, input_modalities=("text", "image")),
    ):
        assert not gateway_supports_floor(bad, floors)
        assert not any(endpoint_meets_privacy_requirement(bad, f) for f in floors)
    assert not endpoint_meets_privacy_requirement(replace(ep, model_id="other"), PRIVACY_TIER_TRUSTED)


@pytest.mark.parametrize("field", ["provider_e2ee", "provider_confidential_compute", "provider_zero_data_retention"])
def test_peanut_needs_each_prerequisite(monkeypatch, field) -> None:
    ep = MODEL_ENDPOINTS[PEANUT_ENDPOINT]
    monkeypatch.setitem(PROVIDERS, ep.provider, replace(PROVIDERS[ep.provider], **{field: False}))
    assert not endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_TRUSTED)


def test_peanut_gcp_only(monkeypatch) -> None:
    ep = MODEL_ENDPOINTS[PEANUT_ENDPOINT]
    allowed = {"us-central1", "us-west1", "us-east4", "europe-west4"}
    snapshot = _gateway_regions(ep)
    assert snapshot.requires_explicit_origin and set(snapshot.only) == allowed
    for region in allowed | {"", "eu-west-1", "eu-west-3", "uaenorth", "australiaeast", "southamerica-east1"}:
        assert provider_model_available_from_gateway_region(ep.provider, ep.model_id, region) == (region in allowed)
        monkeypatch.setenv("TR_ENVIRONMENT", "production")
        monkeypatch.setenv("TR_SERVING_REGION", region)
        monkeypatch.setenv("TR_PRIMARY_REGION", region)
        models = {ep.model_id: MODELS[ep.model_id]}
        routes = {ep.id: ep}
        apply_gateway_admission_holds(models, routes)
        assert bool(routes) == bool(models) == (region in allowed or region == "southamerica-east1")


@pytest.mark.parametrize("origin", [
    None, "", "unknown-region", "southamerica-east1", "eu-west-1", "eu-west-3",
    "aws-eu-west-1", "aws-eu-west-3", "uaenorth", "australiaeast", "azure-uaenorth",
    "azure-australiaeast", "us-central1", "us-east4", "us-west1", "europe-west4",
])
def test_peanut_authorization_requires_the_actual_gateway_origin(origin: str | None) -> None:
    request = CandidateRequest(
        route_type="chat.completions", route_model_id=PEANUT_ID, body_region=origin,
        routing_body={"model": PEANUT_ID, "provider": {
            "usage": "credits", "min_privacy": "trusted", "allow_fallbacks": False, "data_collection": "deny",
        }},
    )
    plan = plan_route(request, Settings(environment="test"), region="us-central1")
    resolved = resolve_candidates(plan, request, region="us-central1", at=datetime.now(UTC))
    allowed = origin in {"us-central1", "us-east4", "us-west1", "europe-west4"}
    assert [ep.id for _, ep in resolved.candidates] == ([PEANUT_ENDPOINT] if allowed else [])


@pytest.mark.parametrize("pin", [None, "hixtube"])
def test_peanut_trusted_gateway_authorization_and_settlement(pin: str | None) -> None:
    client, key = _client_and_key()
    request = {
        "api_key_hash": key["hash"], "model": PEANUT_ID,
        "route_type": "chat.completions", "region": "us-central1",
        "estimated_input_tokens": 100, "max_output_tokens": 256,
        "requested_parameters": ["max_tokens"], "input_modalities": ["text"],
        "provider": {"min_privacy": "trusted", "allow_fallbacks": False, "data_collection": "deny",
                     **({"only": [pin]} if pin else {})},
    }
    response = client.post("/v1/internal/gateway/authorize", json=request)
    assert response.status_code == 200
    auth = response.json()["data"]
    assert auth["requested_model"] == PEANUT_ID
    assert len(auth["route_candidates"]) == 1
    for choice in (auth, *auth["route_candidates"]):
        assert choice["provider"] == "trustedrouter" and choice["model"] == PEANUT_ID
        assert choice["upstream_model"] == "vertex-0.6-15m-instruct-q4-0"
        assert choice["endpoint_id"] == PEANUT_ENDPOINT and choice["usage_type"] == "Credits"
        assert not choice.get("byok_provider") and not choice.get("byok_secret_ref")
    assert not auth.get("broadcast_destinations")
    settled = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"], "selected_endpoint": PEANUT_ENDPOINT,
        "actual_input_tokens": 100, "actual_output_tokens": 200,
    })
    assert settled.status_code == 200
    receipt = settled.json()["data"]
    assert receipt["model"] == PEANUT_ID and receipt["provider"] == "trustedrouter"
    assert receipt["cost_microdollars"] == 3
