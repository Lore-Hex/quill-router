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
    WALNUT_ENDPOINT,
    WALNUT_ID,
    provider_model_available_from_gateway_region,
)
from trusted_router.routing import chat_route_endpoint_candidates
from trusted_router.routing_candidates import meta_candidate_models
from trusted_router.routing_snapshot import _gateway_regions, live_requested_models


@pytest.fixture(params=[
    (PEANUT_ID, PEANUT_ENDPOINT, "vertex-0.6-15m-instruct-q4-0"),
    (WALNUT_ID, WALNUT_ENDPOINT, "nkthebass/tinybrainbot-53m-a9m-hybrid-instruct-pure-q4-0"),
])
def local_model(request):
    return request.param


def test_single_local_trusted_route(local_model) -> None:
    model_id, endpoint_id, native = local_model
    ep = MODEL_ENDPOINTS[endpoint_id]
    assert endpoints_for_model(model_id) == [ep]
    assert ep.id == f"{model_id}@trustedrouter/prepaid"
    assert ep.upstream_id == native
    row = model_to_openrouter_shape(MODELS[model_id])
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
        "model": model_id,
        "provider": {"min_privacy": "trusted", "data_collection": "deny", "allow_fallbacks": False},
    }, Settings())
    assert [candidate for _, candidate in candidates] == [ep]
    for alias in ("trusted", "confidential", "zdr", "auto", "cheap", "fast"):
        assert model_id not in {m.id for m in meta_candidate_models(f"trustedrouter/{alias}")}
    assert model_id in {entry.id for entry in live_requested_models(Settings())}
    for request in (
        {"model": model_id + "-2025-04-14"},
        {"model": model_id + ":free"},
        {"model": native},
        {"models": [model_id]},
        {"model": model_id, "models": ["trustedrouter/auto"]},
        {"model": model_id, "provider": {"ignore": ["hixtube"]}},
        {"model": model_id, "provider": {"only": ["trustedrouter"]}},
        {"model": model_id, "provider": {"only": ["hixtube"], "usage": "byok"}},
        {"model": model_id, "provider": {"only": ["maple"]}},
        {"models": ["trustedrouter/auto", model_id]},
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
    assert "Trusted only on hixtube/peanut and hixtube/walnut" in page.text
    assert 'href="/models/hixtube/walnut"' in page.text
    walnut = client.get("/models/hixtube/walnut")
    assert walnut.status_code == 200 and "TinyBrainBot 53M in pure 4-bit Q4_0" in walnut.text
    assert "378 ms" not in walnut.text and "Superintelligence" not in walnut.text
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


def test_local_does_not_trust_the_namespace_or_other_credentials(local_model) -> None:
    model_id, endpoint_id, native = local_model
    ep = MODEL_ENDPOINTS[endpoint_id]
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
def test_local_needs_each_prerequisite(local_model, monkeypatch, field) -> None:
    model_id, endpoint_id, native = local_model
    ep = MODEL_ENDPOINTS[endpoint_id]
    monkeypatch.setitem(PROVIDERS, ep.provider, replace(PROVIDERS[ep.provider], **{field: False}))
    assert not endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_TRUSTED)


def test_local_gcp_only(local_model, monkeypatch) -> None:
    model_id, endpoint_id, native = local_model
    ep = MODEL_ENDPOINTS[endpoint_id]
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
def test_local_authorization_requires_the_actual_gateway_origin(local_model, origin: str | None) -> None:
    model_id, endpoint_id, native = local_model
    request = CandidateRequest(
        route_type="chat.completions", route_model_id=model_id, body_region=origin,
        routing_body={"model": model_id, "provider": {
            "usage": "credits", "min_privacy": "trusted", "allow_fallbacks": False, "data_collection": "deny",
        }},
    )
    plan = plan_route(request, Settings(environment="test"), region="us-central1")
    resolved = resolve_candidates(plan, request, region="us-central1", at=datetime.now(UTC))
    allowed = origin in {"us-central1", "us-east4", "us-west1", "europe-west4"}
    assert [ep.id for _, ep in resolved.candidates] == ([endpoint_id] if allowed else [])


@pytest.mark.parametrize("pin", [None, "hixtube"])
def test_local_trusted_gateway_authorization_and_settlement(local_model, pin: str | None) -> None:
    model_id, endpoint_id, native = local_model
    client, key = _client_and_key()
    request = {
        "api_key_hash": key["hash"], "model": model_id,
        "route_type": "chat.completions", "region": "us-central1",
        "estimated_input_tokens": 100, "max_output_tokens": 256,
        "requested_parameters": ["max_tokens"], "input_modalities": ["text"],
        "provider": {"min_privacy": "trusted", "allow_fallbacks": False, "data_collection": "deny",
                     **({"only": [pin]} if pin else {})},
    }
    response = client.post("/v1/internal/gateway/authorize", json=request)
    assert response.status_code == 200
    auth = response.json()["data"]
    assert auth["requested_model"] == model_id
    assert len(auth["route_candidates"]) == 1
    for choice in (auth, *auth["route_candidates"]):
        assert choice["provider"] == "trustedrouter" and choice["model"] == model_id
        assert choice["upstream_model"] == native
        assert choice["endpoint_id"] == endpoint_id and choice["usage_type"] == "Credits"
        assert not choice.get("byok_provider") and not choice.get("byok_secret_ref")
    assert not auth.get("broadcast_destinations")
    settled = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"], "selected_endpoint": endpoint_id,
        "actual_input_tokens": 100, "actual_output_tokens": 200,
    })
    assert settled.status_code == 200
    receipt = settled.json()["data"]
    assert receipt["model"] == model_id and receipt["provider"] == "trustedrouter"
    assert receipt["cost_microdollars"] == 3
