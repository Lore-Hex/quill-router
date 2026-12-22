from dataclasses import replace

import pytest
from fastapi import HTTPException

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
from trusted_router.routing_snapshot import _gateway_regions


def test_peanut_single_local_trusted_route() -> None:
    ep = MODEL_ENDPOINTS[PEANUT_ENDPOINT]
    assert endpoints_for_model(PEANUT_ID) == [ep]
    assert ep.id == "hixtube/peanut@trustedrouter/prepaid"
    assert ep.upstream_id == "vertex-0.6-15m-instruct-q4-0"
    row = model_to_openrouter_shape(MODELS[PEANUT_ID])
    assert row["trustedrouter"]["privacy_tier_label"] == "Trusted"
    assert row["trustedrouter"]["endpoints"][0]["privacy_tier"] == 4
    assert row["pricing"] == {"prompt": "0.00000001", "completion": "0.00000001"}
    assert row["supported_parameters"] == ["max_tokens"]
    assert ep.max_completion_tokens == 1024 and ep.context_length == 2048
    candidates = chat_route_endpoint_candidates({
        "model": PEANUT_ID,
        "provider": {"min_privacy": "trusted", "data_collection": "deny", "allow_fallbacks": False},
    }, Settings())
    assert [candidate for _, candidate in candidates] == [ep]
    for alias in ("trusted", "confidential", "zdr", "auto", "cheap", "fast"):
        assert PEANUT_ID not in {m.id for m in meta_candidate_models(f"trustedrouter/{alias}")}
    for request in (
        {"model": PEANUT_ID, "models": ["trustedrouter/auto"]},
        {"model": PEANUT_ID, "provider": {"only": ["hixtube"]}},
        {"models": ["trustedrouter/auto", PEANUT_ID]},
    ):
        with pytest.raises(HTTPException):
            chat_route_endpoint_candidates(request, Settings())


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
