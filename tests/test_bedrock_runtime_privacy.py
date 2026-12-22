from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tests.pinned_manifests import serve_committed_route
from trusted_router.authorize_candidates import CandidateRequest, plan_route, resolve_candidates
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_ZERO_RETENTION
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.catalog_privacy import (
    endpoint_meets_privacy_requirement,
    endpoint_retention_metadata,
)
from trusted_router.config import Settings
from trusted_router.provider_contracts import (
    BEDROCK_RUNTIME_PROFILES,
    provider_model_available_from_gateway_region,
    qualified_gateway_origin_names,
)
from trusted_router.routing_snapshot import _gateway_regions


def test_sonnet_56_pinned_credits_uses_qualified_gateways_only(monkeypatch, tmp_path):
    model = "anthropic/claude-sonnet-5.6"
    identity = f"{model}@amazon-bedrock/prepaid"
    serve_committed_route(monkeypatch, tmp_path, identity)
    origins = {"us-central1", "us-east4", "europe-west4", "us-west1"}
    assert set(_gateway_regions(MODEL_ENDPOINTS[identity]).only) == origins
    assert not any(key.startswith("anthropic/claude-opus-5.6@amazon-bedrock/") for key in MODEL_ENDPOINTS)
    for origin in origins | {"aws-eu-west-3", "azure-uaenorth", "southamerica-east1", "", None}:
        assert not provider_model_available_from_gateway_region("amazon-bedrock", "anthropic/claude-opus-5.6", origin or "")
        request = CandidateRequest(
            route_type="chat.completions", route_model_id=model,
            routing_body={"model": model, "provider": {
                "only": ["amazon-bedrock"], "allow_fallbacks": False,
                "usage": "credits", "min_privacy": "zdr", "data_collection": "deny",
            }},
            body_region=origin,
        )
        plan = plan_route(request, Settings(environment="test"), region="us-central1")
        resolved = resolve_candidates(plan, request, region="us-central1", at=datetime(2026, 12, 22, tzinfo=UTC))
        routes = [(ep.id, ep.upstream_id, ep.usage_type) for _, ep in resolved.candidates]
        assert routes == ([(identity, "us.anthropic.claude-sonnet-5-6", "Credits")] if origin in origins else [])


@pytest.mark.parametrize("model,profile", BEDROCK_RUNTIME_PROFILES.items())
@pytest.mark.parametrize("variant", ["approved", "mantle", "global", "byok", "different-model", "missing"])
def test_only_exact_managed_runtime_profiles_can_be_zdr(model, profile, variant):
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="amazon-bedrock",
                       model_id=model, upstream_id=profile, usage_type="Credits")
    if variant == "mantle":
        endpoint = replace(endpoint, upstream_id=profile.removeprefix("us."))
    elif variant == "global":
        endpoint = replace(endpoint, upstream_id=profile.replace("us.", "global.", 1))
    elif variant == "byok":
        endpoint = replace(endpoint, usage_type="BYOK")
    elif variant == "different-model":
        endpoint = replace(endpoint, model_id="anthropic/claude-new")
    elif variant == "missing":
        endpoint = replace(endpoint, upstream_id=None)
    metadata = endpoint_retention_metadata(endpoint)
    assert metadata["strict_zdr_eligible"] is (variant == "approved")
    assert endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_ZERO_RETENTION) is (variant == "approved")
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)


@pytest.mark.parametrize("region", ["us-central1", "us-east4", "europe-west4", "us-west1", "aws-eu-west-1", "azure-uaenorth", ""])
def test_unqualified_gateway_never_gets_runtime_route(monkeypatch, region):
    from trusted_router import provider_contracts

    monkeypatch.setattr(provider_contracts, "BEDROCK_RUNTIME_GATEWAY_REGIONS", frozenset())
    model = "anthropic/claude-haiku-5.5"
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="amazon-bedrock",
                       model_id=model, upstream_id=BEDROCK_RUNTIME_PROFILES[model], usage_type="Credits")
    assert not provider_model_available_from_gateway_region("amazon-bedrock", model, region)
    snapshot = _gateway_regions(endpoint)
    assert snapshot.only == () and snapshot.requires_explicit_origin
    monkeypatch.setenv("TR_SERVING_REGION", region)
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert not endpoints


@pytest.mark.parametrize("region", ["aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast"])
def test_qualified_runtime_does_not_expand_legacy_mantle_regions(monkeypatch, region):
    from trusted_router import provider_contracts

    qualified = frozenset({region})
    monkeypatch.setattr(provider_contracts, "BEDROCK_RUNTIME_GATEWAY_REGIONS", qualified)
    model = "anthropic/claude-haiku-5.5"
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="amazon-bedrock",
                       model_id=model, upstream_id=BEDROCK_RUNTIME_PROFILES[model], usage_type="Credits")
    assert provider_model_available_from_gateway_region("amazon-bedrock", model, region)
    assert not provider_model_available_from_gateway_region("amazon-bedrock", "qwen/qwen3-32b", region)
    snapshot = _gateway_regions(endpoint)
    assert snapshot.only == tuple(sorted(qualified_gateway_origin_names(qualified)))
    assert snapshot.requires_explicit_origin
    for origin in snapshot.only:
        assert provider_model_available_from_gateway_region("amazon-bedrock", model, origin)
        assert not provider_model_available_from_gateway_region("amazon-bedrock", "qwen/qwen3-32b", origin)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert endpoints == {endpoint.id: endpoint}
