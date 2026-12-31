from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tests.fixture_routes import serve_on_fixture_route
from tests.lifecycle_clock import catalog_predates
from tests.pinned_manifests import serve_committed_route
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_data import model_vendor_provider_slugs
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.provider_contracts import (
    BEDROCK_GATEWAY_REGIONS,
    BEDROCK_RUNTIME_GATEWAY_REGIONS,
    BEDROCK_RUNTIME_PROFILES,
    DEEPSEEK_FLASH_1214,
    MAPLE_FLASH_1214_NATIVE_ID,
    MAPLE_GATEWAY_REGIONS,
    MAPLE_INKLING_MODEL_ID,
    MAPLE_INKLING_NATIVE_ID,
    MAPLE_MODEL_ID,
    MAPLE_NATIVE_ID,
    MAPLE_UNCENSORED_1214_MODEL_ID,
    MAPLE_UNCENSORED_1214_NATIVE_ID,
    provider_model_available_from_gateway_region,
    qualified_gateway_origin_names,
)
from trusted_router.provider_lifecycle import MAPLE_INKLING_UNCENSORED_RETIREMENT_AT
from trusted_router.routing_snapshot import _gateway_regions


def _fixture_route(monkeypatch, provider, model):
    return serve_on_fixture_route(
        monkeypatch, model, provider, author=model.split("/", 1)[0],
        upstream_id=(MAPLE_UNCENSORED_1214_NATIVE_ID if model == MAPLE_UNCENSORED_1214_MODEL_ID
                     else MAPLE_NATIVE_ID if provider == "maple" else BEDROCK_RUNTIME_PROFILES[model]),
    )


@pytest.mark.parametrize("provider,model", [
    ("maple", MAPLE_MODEL_ID),
    *(("amazon-bedrock", model) for model in BEDROCK_RUNTIME_PROFILES),
])
@pytest.mark.parametrize("setting,region", [
    ("TR_PRIMARY_REGION", "eu-west-1"),
    ("TR_PRIMARY_REGION", "eu-west-3"),
    ("TR_PRIMARY_REGION", "uaenorth"),
    ("TR_SERVING_REGION", "southamerica-east1"),
])
def test_runtime_catalog_uses_real_control_plane_region_settings(monkeypatch, provider, model, setting, region):
    monkeypatch.delenv("TR_SERVING_REGION", raising=False)
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.setenv(setting, region)
    endpoint = _fixture_route(monkeypatch, provider, model)
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    held = model == "anthropic/claude-sonnet-5.6" and region != "southamerica-east1"
    assert endpoints == ({} if held else {endpoint.id: endpoint})
    # South America is CP-only; AWS/Azure also use native names on the wire.
    assert provider_model_available_from_gateway_region(provider, model, region) is (
        not held and region != "southamerica-east1"
    )


@pytest.mark.parametrize("region", ["eu-west-2", "westus", "future-region", ""])
def test_runtime_catalog_unknown_control_plane_still_fails_closed(monkeypatch, region):
    monkeypatch.delenv("TR_SERVING_REGION", raising=False)
    monkeypatch.setenv("TR_PRIMARY_REGION", region)
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    endpoints = {e.id: e for e in MODEL_ENDPOINTS.values()
                 if e.provider == "maple" or (e.provider == "amazon-bedrock" and e.model_id in BEDROCK_RUNTIME_PROFILES)}
    assert endpoints
    apply_gateway_admission_holds({}, endpoints)
    assert not endpoints


@pytest.mark.parametrize("region", ["eu-west-1", "eu-west-3", "uaenorth", "southamerica-east1"])
@pytest.mark.parametrize("qualified", [frozenset(), frozenset({"azure-australiaeast"})])
def test_control_plane_alias_does_not_admit_unqualified_fleet(monkeypatch, region, qualified):
    from trusted_router import provider_contracts

    monkeypatch.setattr(provider_contracts, "MAPLE_GATEWAY_REGIONS", qualified)
    monkeypatch.setattr(provider_contracts, "MAPLE_ERGO_GATEWAY_REGIONS", qualified)
    monkeypatch.setattr(provider_contracts, "BEDROCK_RUNTIME_GATEWAY_REGIONS", qualified)
    monkeypatch.setattr(provider_contracts, "MAPLE_INKLING_GATEWAY_REGIONS", qualified)
    monkeypatch.setattr(provider_contracts, "MAPLE_UNCENSORED_1214_GATEWAY_REGIONS", qualified)
    monkeypatch.setattr(provider_contracts, "MAPLE_FLASH_1214_GATEWAY_REGIONS", qualified)
    monkeypatch.delenv("TR_SERVING_REGION", raising=False)
    monkeypatch.setenv("TR_PRIMARY_REGION", region)
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    endpoints = {e.id: e for e in MODEL_ENDPOINTS.values()
                 if e.provider == "maple" or (e.provider == "amazon-bedrock" and e.model_id in BEDROCK_RUNTIME_PROFILES)}
    assert endpoints
    apply_gateway_admission_holds({}, endpoints)
    assert not endpoints


def test_release_admission_names_exact_gateway_fleets_without_expanding_mantle():
    expected = frozenset({
        "us-central1", "us-east4", "europe-west4", "us-west1",
        "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
    })
    assert MAPLE_GATEWAY_REGIONS == BEDROCK_RUNTIME_GATEWAY_REGIONS == expected
    assert BEDROCK_GATEWAY_REGIONS == expected - {
        "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
    }
    for region in expected:
        assert provider_model_available_from_gateway_region("maple", MAPLE_MODEL_ID, region)
        for model in BEDROCK_RUNTIME_PROFILES:
            admitted = model != "anthropic/claude-sonnet-5.6" or region in BEDROCK_GATEWAY_REGIONS
            assert provider_model_available_from_gateway_region("amazon-bedrock", model, region) is admitted
    for unknown in ("", "aws-us-east-1", "azure-westus", "future-region"):
        assert not provider_model_available_from_gateway_region("maple", MAPLE_MODEL_ID, unknown)
        for model in BEDROCK_RUNTIME_PROFILES:
            assert not provider_model_available_from_gateway_region("amazon-bedrock", model, unknown)


@pytest.mark.parametrize("environment,admitted", [("local", True), ("test", True), ("production", False), ("prod", False)])
def test_preview_default_never_substitutes_for_production_region_evidence(monkeypatch, environment, admitted):
    monkeypatch.delenv("TR_SERVING_REGION", raising=False)
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_ENVIRONMENT", environment)
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                       model_id=MAPLE_MODEL_ID, upstream_id=MAPLE_NATIVE_ID, usage_type="Credits")
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert bool(endpoints) is admitted


def test_maple_checkpoint_names_its_weights_author_not_host():
    # The pinned i02 workload uses dealignai's immutable uncensored checkpoint.
    # Renaming a stock model into the host's namespace would misstate provenance.
    assert MAPLE_MODEL_ID == "dealignai/deepseek-v4.1-flash-1017-uncensored"
    assert MAPLE_NATIVE_ID == "deepseek-v4-1-flash-1017-uncensored"
    assert "maple" not in model_vendor_provider_slugs(MAPLE_MODEL_ID)
    assert "deepseek" in model_vendor_provider_slugs("deepseek/deepseek-v4.1-flash")


@pytest.mark.parametrize("origin,admitted", [
    (None, False), ("", False), ("unknown-region", False), ("southamerica-east1", False),
    ("eu-west-1", False), ("eu-west-3", False), ("uaenorth", False), ("australiaeast", False),
    ("us-central1", True), ("us-west1", True), ("us-east4", True), ("europe-west4", True),
    ("aws-eu-west-3", False), ("azure-uaenorth", False),
])
@pytest.mark.parametrize("privacy", ["confidential", "trusted"])
@pytest.mark.parametrize("model,native", [
    ("amazon/ergo", "ergo"),
    *(((MAPLE_INKLING_MODEL_ID, MAPLE_INKLING_NATIVE_ID),) if catalog_predates(MAPLE_INKLING_UNCENSORED_RETIREMENT_AT) else ()),
    (MAPLE_UNCENSORED_1214_MODEL_ID, MAPLE_UNCENSORED_1214_NATIVE_ID),
    (DEEPSEEK_FLASH_1214, MAPLE_FLASH_1214_NATIVE_ID),
])
def test_maple_authorization_does_not_infer_the_gateways_origin(
    monkeypatch, tmp_path, origin, admitted, privacy, model, native,
):
    from fastapi import HTTPException

    from trusted_router.authorize_candidates import CandidateRequest, plan_route, resolve_candidates
    from trusted_router.config import Settings

    # This is the gateway-origin admission rule for the committed Maple route,
    # not whether Maple serves it this hour: the hourly refresh holds a route
    # the provider refuses (provider-route-unserved), and that hold must not
    # fail the refresh's own snapshot.
    serve_committed_route(monkeypatch, tmp_path, f"{model}@maple/prepaid")
    request = CandidateRequest(
        route_type="chat.completions", route_model_id=model,
        routing_body={"model": model, "provider": {
            "only": ["maple"], "allow_fallbacks": False, "min_privacy": privacy,
        }},
        body_region=origin,
    )
    plan = plan_route(request, Settings(environment="test"), region="us-central1")
    if privacy == "trusted" and model == "amazon/ergo":
        with pytest.raises(HTTPException) as rejected:
            resolve_candidates(plan, request, region="us-central1", at=datetime(2026, 10, 29, tzinfo=UTC))
        assert rejected.value.status_code == 400
        assert rejected.value.detail["error"]["type"] == "model_not_supported"
        return
    resolved = resolve_candidates(
        plan, request, region="us-central1", at=datetime(2026, 10, 29, tzinfo=UTC),
    )
    assert bool(resolved.candidates) is admitted
    if admitted:
        assert len(resolved.candidates) == 1
        endpoint = resolved.candidates[0][1]
        assert (endpoint.provider, endpoint.upstream_id, endpoint.usage_type) == (
            "maple", native, "Credits",
        )


@pytest.mark.parametrize("region", [
    "us-central1", "us-east4", "europe-west4", "us-west1",
    "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast", "",
    "eu-west-1", "eu-west-3", "uaenorth", "australiaeast",
])
def test_maple_requires_qualified_gateway_region(monkeypatch, region):
    from trusted_router import provider_contracts

    monkeypatch.setattr(provider_contracts, "MAPLE_GATEWAY_REGIONS", frozenset())
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                       model_id=MAPLE_MODEL_ID, upstream_id=MAPLE_NATIVE_ID, usage_type="Credits")
    assert not provider_model_available_from_gateway_region("maple", MAPLE_MODEL_ID, region)
    snapshot = _gateway_regions(endpoint)
    assert snapshot.only == () and snapshot.requires_explicit_origin
    monkeypatch.setenv("TR_SERVING_REGION", region)
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert not endpoints


def test_maple_unknown_model_never_inherits_qualified_regions(monkeypatch):
    from trusted_router import provider_contracts

    monkeypatch.setattr(provider_contracts, "MAPLE_GATEWAY_REGIONS", frozenset({"us-central1"}))
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                       model_id="deepseek/deepseek-v4.1-flash", usage_type="Credits")
    assert not provider_model_available_from_gateway_region("maple", endpoint.model_id, "us-central1")
    assert _gateway_regions(endpoint).only == ()
    monkeypatch.setenv("TR_SERVING_REGION", "us-central1")
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert not endpoints


@pytest.mark.parametrize("region", [
    "us-central1", "us-east4", "europe-west4", "us-west1",
    "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
])
def test_qualified_maple_region_admits_only_reviewed_workload(monkeypatch, region):
    from trusted_router import provider_contracts

    qualified = frozenset({region})
    monkeypatch.setattr(provider_contracts, "MAPLE_GATEWAY_REGIONS", qualified)
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                       model_id=MAPLE_MODEL_ID, upstream_id=MAPLE_NATIVE_ID, usage_type="Credits")
    assert provider_model_available_from_gateway_region("maple", MAPLE_MODEL_ID, region)
    snapshot = _gateway_regions(endpoint)
    assert snapshot.only == tuple(sorted(qualified_gateway_origin_names(qualified)))
    assert snapshot.requires_explicit_origin
    monkeypatch.setenv("TR_SERVING_REGION", region)
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert endpoints == {endpoint.id: endpoint}


@pytest.mark.parametrize("provider,model", [
    ("maple", MAPLE_UNCENSORED_1214_MODEL_ID),
    *(("amazon-bedrock", model) for model in BEDROCK_RUNTIME_PROFILES),
])
@pytest.mark.parametrize("fleet,native", [
    ("aws-eu-west-1", "eu-west-1"), ("aws-eu-west-3", "eu-west-3"),
    ("azure-uaenorth", "uaenorth"), ("azure-australiaeast", "australiaeast"),
])
def test_native_gateway_origin_authorization_and_snapshot_follow_qualification(monkeypatch, provider, model, fleet, native):
    from trusted_router import provider_contracts
    from trusted_router.authorize_candidates import CandidateRequest, plan_route, resolve_candidates
    from trusted_router.config import Settings

    endpoint = _fixture_route(monkeypatch, provider, model)
    contract = "MAPLE_UNCENSORED_1214_GATEWAY_REGIONS" if provider == "maple" else "BEDROCK_RUNTIME_GATEWAY_REGIONS"
    for qualified in (frozenset({fleet}), frozenset({"us-central1"}), frozenset()):
        monkeypatch.setattr(provider_contracts, contract, qualified)
        snapshot = _gateway_regions(endpoint)
        assert snapshot.requires_explicit_origin
        for origin in (fleet, native, None, "", "southamerica-east1", "eu-west-2", "westus", "future-region"):
            request = CandidateRequest(
                route_type="chat.completions", route_model_id=model,
                routing_body={"model": model, "provider": {
                    "only": [provider], "allow_fallbacks": False,
                    "min_privacy": "confidential" if provider == "maple" else "zdr",
                }},
                body_region=origin,
            )
            plan = plan_route(request, Settings(environment="test"), region="us-central1")
            if provider == "maple" and not qualified:
                # Without any reviewed region the worker loses Confidential eligibility too.
                from fastapi import HTTPException

                with pytest.raises(HTTPException) as exc:
                    resolve_candidates(plan, request, region="us-central1", at=datetime(2026, 10, 29, tzinfo=UTC))
                assert exc.value.status_code == 400
                assert not snapshot.only
                continue
            resolved = resolve_candidates(plan, request, region="us-central1", at=datetime(2026, 10, 29, tzinfo=UTC))
            admitted = model != "anthropic/claude-sonnet-5.6" and fleet in qualified and origin in (fleet, native)
            assert bool(resolved.candidates) is admitted
            assert (origin in snapshot.only) is admitted


@pytest.mark.parametrize("origin", ["eu-west-1", "eu-west-3", "uaenorth", "australiaeast"])
def test_native_origin_aliases_do_not_qualify_mantle_or_unreviewed_models(origin):
    assert not provider_model_available_from_gateway_region("amazon-bedrock", "unknown/model", origin)
    assert not provider_model_available_from_gateway_region("maple", "deepseek/deepseek-v4.1-flash", origin)


@pytest.mark.parametrize("qualified", [frozenset(), frozenset({"aws-eu-west-1"})])
@pytest.mark.parametrize("native,usage", [("ergo", "Credits"), (MAPLE_NATIVE_ID, "Credits"), ("ergo", "BYOK"), (None, "Credits")])
def test_ergo_snapshot_catalog_and_privacy_require_own_qualification(monkeypatch, qualified, native, usage):
    from trusted_router import provider_contracts
    from trusted_router.catalog_privacy import endpoint_confidential_compute

    monkeypatch.setattr(provider_contracts, "MAPLE_ERGO_GATEWAY_REGIONS", qualified)
    monkeypatch.setenv("TR_SERVING_REGION", "eu-west-1")
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                       model_id="amazon/ergo", upstream_id=native, usage_type=usage)
    admitted = bool(qualified) and native == "ergo" and usage == "Credits"
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert bool(endpoints) is admitted
    assert endpoint_confidential_compute(endpoint) is admitted
    assert _gateway_regions(endpoint).only == (("aws-eu-west-1", "eu-west-1") if admitted else ())
    assert not provider_model_available_from_gateway_region("maple", "amazon/ergo", "us-central1")


@pytest.mark.parametrize("qualified", [frozenset(), frozenset({"us-central1"})])
@pytest.mark.parametrize("model,native,usage", [
    (MAPLE_INKLING_MODEL_ID, MAPLE_INKLING_NATIVE_ID, "Credits"),
    (MAPLE_INKLING_MODEL_ID, MAPLE_INKLING_NATIVE_ID, "BYOK"),
    (MAPLE_INKLING_MODEL_ID, "inkling-2-small", "Credits"),
    ("thinkingmachines/inkling-2-small", MAPLE_INKLING_NATIVE_ID, "Credits"),
])
def test_inkling_privacy_and_snapshot_require_exact_qualified_worker(monkeypatch, qualified, model, native, usage):
    from trusted_router import provider_contracts
    from trusted_router.catalog_privacy import (
        endpoint_confidential_compute,
        endpoint_zero_data_retention,
    )

    monkeypatch.setattr(provider_contracts, "MAPLE_INKLING_GATEWAY_REGIONS", qualified)
    monkeypatch.setenv("TR_SERVING_REGION", "us-central1")
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                       model_id=model, upstream_id=native, usage_type=usage)
    admitted = bool(qualified) and (model, native, usage) == (MAPLE_INKLING_MODEL_ID, MAPLE_INKLING_NATIVE_ID, "Credits")
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert bool(endpoints) is admitted
    assert endpoint_confidential_compute(endpoint) is admitted
    assert endpoint_zero_data_retention(endpoint) is admitted
    assert _gateway_regions(endpoint).only == (("us-central1",) if admitted else ())

@pytest.mark.parametrize("provider,author,native,usage,allowed", [
    ("tinfoil", "deepseek", "deepseek-v4-1-flash-1214", "Credits", True),
    ("tinfoil", "deepseek", "deepseek-v4-1-flash-1214", "BYOK", True),
    ("tinfoil", "deepseek", "deepseek-v4-1-flash", "Credits", False),
    ("maple", "deepseek", "deepseek-v4-1-flash-1214", "Credits", True),
    ("maple", "deepseek", "deepseek-v4-1-flash-1214", "BYOK", False),
    ("maple", "deepseek", "deepseek-v4-1-flash", "Credits", False),
    ("maple", "deepseek", "deepseek-v4-1-flash-1214-uncensored", "Credits", False),
    ("maple", "benthecarman", "deepseek-v4-1-flash-1214-uncensored", "Credits", True),
    ("maple", "benthecarman", "deepseek-v4-1-flash-1214-uncensored", "BYOK", False),
    ("maple", "benthecarman", "deepseek-v4-1-flash-1214", "Credits", False),
    ("maple", "benthecarman", MAPLE_NATIVE_ID, "Credits", False),
])
@pytest.mark.parametrize("region", ["us-central1", "us-west1", "eu-west-1", "uaenorth", "unknown"])
def test_flash_1214_scoped_to_reviewed_identity_and_fleet(monkeypatch, provider, author, native, usage, allowed, region):
    from trusted_router.catalog_privacy import endpoint_confidential_compute, endpoint_e2ee

    monkeypatch.setenv("TR_SERVING_REGION", region)
    model_id = f"{author}/deepseek-v4.1-flash-1214" + ("-uncensored" if author == "benthecarman" else "")
    endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider=provider, model_id=model_id,
                       upstream_id=native, usage_type=usage)
    endpoints = {endpoint.id: endpoint}
    apply_gateway_admission_holds({}, endpoints)
    assert bool(endpoints) is (allowed and region in {"us-central1", "us-west1"})
    if endpoints:
        assert endpoint_confidential_compute(endpoint) and endpoint_e2ee(endpoint)
        assert set(_gateway_regions(endpoint).only) == {"us-central1", "us-east4", "europe-west4", "us-west1"}


@pytest.mark.parametrize("held", ["MAPLE_FLASH_1214_GATEWAY_REGIONS", "MAPLE_UNCENSORED_1214_GATEWAY_REGIONS"])
def test_maple_flash_workers_qualify_independently(monkeypatch, held):
    from trusted_router import provider_contracts
    from trusted_router.catalog_privacy import (
        endpoint_confidential_compute,
        endpoint_zero_data_retention,
    )

    monkeypatch.setattr(provider_contracts, held, frozenset())
    monkeypatch.setenv("TR_SERVING_REGION", "us-central1")
    for flag, model, native in [
        ("MAPLE_FLASH_1214_GATEWAY_REGIONS", DEEPSEEK_FLASH_1214, MAPLE_FLASH_1214_NATIVE_ID),
        ("MAPLE_UNCENSORED_1214_GATEWAY_REGIONS", MAPLE_UNCENSORED_1214_MODEL_ID, MAPLE_UNCENSORED_1214_NATIVE_ID),
    ]:
        endpoint = replace(next(iter(MODEL_ENDPOINTS.values())), provider="maple",
                           model_id=model, upstream_id=native, usage_type="Credits")
        endpoints = {endpoint.id: endpoint}
        apply_gateway_admission_holds({}, endpoints)
        assert bool(endpoints) is (held != flag)
        assert endpoint_confidential_compute(endpoint) is (held != flag)
        assert endpoint_zero_data_retention(endpoint) is (held != flag)
        assert bool(_gateway_regions(endpoint).only) is (held != flag)
