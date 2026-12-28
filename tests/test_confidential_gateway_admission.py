"""An unmeasured fallback cannot poison a Confidential gateway authorization."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router import catalog_data, provider_lifecycle, routing_candidates
from trusted_router.authorize_candidates import CandidateRequest, plan_route, resolve_candidates
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    ModelEndpoint,
)
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.catalog_privacy import endpoint_e2ee, endpoint_meets_privacy_requirement
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.config import Settings
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.provider_contracts import provider_model_available_from_gateway_region

MODEL = "deepseek/deepseek-v4.1-flash-1017"
REGION = "europe-west4"
# Confidential.ai retires this route on 2026-12-25. The gateway admission
# contract is checked on the near side of that cutover under every CI clock.
_BEFORE_RETIREMENT = provider_lifecycle.CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT - timedelta(minutes=1)


@pytest.fixture(autouse=True)
def _before_confidential_ai_1017_retirement(monkeypatch):
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: _BEFORE_RETIREMENT)


def _resolve(model, provider, region=REGION):
    req = CandidateRequest("chat.completions", model, {"model": model, "provider": provider}, region)
    plan = plan_route(req, Settings(environment="test"), region=region)
    return [e.id for _, e in resolve_candidates(plan, req, region=region, at=_BEFORE_RETIREMENT).candidates]


@pytest.mark.parametrize("region", [
    "us-central1", "europe-west4", "us-east4", "us-west1", "eu-west-1", "eu-west-3",
    "aws-eu-west-1", "aws-eu-west-3", "uaenorth", "australiaeast", "azure-uaenorth", "azure-australiaeast",
])
def test_confidential_ai_pinned_managed_text_only(monkeypatch, region):
    drop_routes(monkeypatch, MODEL)
    managed = serve_on_fixture_route(
        monkeypatch, MODEL, "confidential-ai", author="deepseek",
        upstream_id="deepseek-ai/DeepSeek-V4.1-Flash-1017", input_modalities=("text",),
    )
    assert _resolve(MODEL, {
        "only": ["confidential-ai"], "usage": "credits", "min_privacy": "confidential",
        "allow_fallbacks": False, "data_collection": "deny",
    }, region) == [managed.id]
    assert gateway_supports_floor(managed, {PRIVACY_TIER_CONFIDENTIAL})
    assert not gateway_supports_floor(managed, {PRIVACY_TIER_TRUSTED})
    assert not endpoint_meets_privacy_requirement(managed, PRIVACY_TIER_TRUSTED)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    for changed in (
        replace(managed, id="alternate"), replace(managed, usage_type="BYOK"),
        replace(managed, model_id="deepseek/new"), replace(managed, upstream_id=None),
        replace(managed, upstream_id="deepseek-ai/DeepSeek-V4.1-Flash"),
        replace(managed, input_modalities=None), replace(managed, input_modalities=("text", "image")),
    ):
        assert not gateway_supports_floor(changed, {PRIVACY_TIER_CONFIDENTIAL})
        assert not endpoint_meets_privacy_requirement(changed, PRIVACY_TIER_CONFIDENTIAL)
        assert endpoint_e2ee(changed) is False
        endpoints = {changed.id: changed}
        apply_gateway_admission_holds({}, endpoints)
        assert not endpoints
    endpoints = {managed.id: managed}
    apply_gateway_admission_holds({}, endpoints)
    assert managed.id in endpoints


@pytest.mark.parametrize("region", ["", "unknown", "southamerica-east1", "eu-west-2", "azure-new"])
def test_confidential_ai_rejects_unqualified_origins(region):
    assert not provider_model_available_from_gateway_region("confidential-ai", MODEL, region)
    assert not provider_model_available_from_gateway_region("confidential-ai", "deepseek/new", REGION)


def test_unreviewed_sibling_does_not_poison_an_approved_primary(monkeypatch):
    drop_routes(monkeypatch, MODEL)
    good = serve_on_fixture_route(monkeypatch, MODEL, "tinfoil", author="deepseek", upstream_id="deepseek-v4-1-flash")
    bad = serve_on_fixture_route(monkeypatch, MODEL, "chutes", author="deepseek", upstream_id="deepseek-ai/DeepSeek-V4.1-Flash-1017-TEE")
    pool = _resolve("trustedrouter/confidential", {"usage": "credits"})
    assert good.id in pool and bad.id not in pool
    # Explicit named requests keep their existing authorization contract; the
    # measured gateway still performs its independent pre-dispatch check.
    assert _resolve(MODEL, {"only": ["chutes"], "min_privacy": "confidential"}) == [bad.id]
    assert _resolve(MODEL, {"only": ["chutes"], "min_privacy": "zdr"}) == [bad.id]


def test_route_identity_and_credential_mode_are_exact():
    managed = ModelEndpoint(id="fixture", model_id="openai/gpt-oss-120b", provider="privatemode",
                            upstream_id="gpt-oss-120b", usage_type="Credits")
    floor = {PRIVACY_TIER_CONFIDENTIAL}
    assert gateway_supports_floor(managed, floor)
    assert not gateway_supports_floor(replace(managed, upstream_id="changed"), floor)
    assert not gateway_supports_floor(replace(managed, usage_type="BYOK"), floor)
    assert gateway_supports_floor(replace(managed, provider="tinfoil", usage_type="BYOK"), floor)
    maple = replace(managed, provider="maple", model_id="amazon/ergo", upstream_id="ergo")
    assert gateway_supports_floor(maple, floor)
    assert not gateway_supports_floor(maple, {PRIVACY_TIER_TRUSTED})
    assert gateway_supports_floor(managed, {PRIVACY_TIER_TRUSTED})


@pytest.mark.parametrize(("region", "available"), [
    ("us-central1", True), ("europe-west4", True), ("us-east4", True), ("us-west1", True),
    ("southamerica-east1", True), ("eu-west-1", False), ("uaenorth", False), ("unknown", False),
])
def test_tinfoil_inkling_catalog_keeps_only_qualified_prepaid(region, available, monkeypatch):
    monkeypatch.setenv("TR_SERVING_REGION", region)
    model = "thinkingmachines/inkling-2-small"
    managed = ModelEndpoint(id="managed", model_id=model, provider="tinfoil",
                            upstream_id="inkling-2-small", usage_type="Credits")
    byok = replace(managed, id="byok", usage_type="BYOK")
    other = replace(managed, id="other", provider="nebius")
    wrong = replace(managed, id="wrong", upstream_id="inkling-2-mini")
    endpoints = {e.id: e for e in [managed, byok, other, wrong]}
    apply_gateway_admission_holds({}, endpoints)
    assert set(endpoints) == ({"managed", "other"} if available else {"other"})
    for floor in [PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED]:
        assert gateway_supports_floor(managed, {floor})
        assert not any(gateway_supports_floor(e, {floor}) for e in (byok, wrong, other))


# Only the gateway's Google builds admit this route; it is outside the shared table.
_GOOGLE_ONLY_CONFIDENTIAL_ROUTES = frozenset({"z-ai/glm-5.3-flash@near-ai/prepaid"})


def _unadmitted_confidential_endpoints() -> list[str]:
    """Return current confidential endpoints refused by the gateway table."""
    return sorted(
        endpoint.id
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.id not in _GOOGLE_ONLY_CONFIDENTIAL_ROUTES
        and endpoint.catalog_is_current()
        and endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
        and not gateway_supports_floor(endpoint, {PRIVACY_TIER_CONFIDENTIAL})
    )


@pytest.mark.provider_health
def test_every_route_shown_as_confidential_is_admitted_by_the_gateway():
    unadmitted = _unadmitted_confidential_endpoints()
    assert not unadmitted, (
        "Confidential routes not admitted by the gateway: "
        f"{unadmitted}. Add the route to confidential_routes.go in quill-cloud-proxy "
        "after a review, release the gateway, then copy the table here."
    )


def test_unadmitted_confidential_endpoints_helper(monkeypatch):
    model = "deepseek/deepseek-v4.1-flash-1214"
    drop_routes(monkeypatch, model)
    unreviewed = serve_on_fixture_route(
        monkeypatch, model, "chutes", author="deepseek",
        upstream_id="deepseek-ai/DeepSeek-V4.1-Flash-1214-UNREVIEWED-TEE",
    )
    assert unreviewed.id in _unadmitted_confidential_endpoints()

    monkeypatch.setitem(
        MODEL_ENDPOINTS,
        unreviewed.id,
        replace(unreviewed, catalog_valid_until=catalog_data._utc_now() - timedelta(seconds=1)),
    )
    assert unreviewed.id not in _unadmitted_confidential_endpoints()

    admitted = serve_on_fixture_route(
        monkeypatch, model, "chutes", author="deepseek",
        upstream_id="deepseek-ai/DeepSeek-V4.1-Flash-1214-TEE",
    )
    assert admitted.id not in _unadmitted_confidential_endpoints()


def test_privacy_candidates_prefer_graded_models_outside_preferred_providers(monkeypatch):
    for endpoint_id in list(MODEL_ENDPOINTS):
        monkeypatch.delitem(MODEL_ENDPOINTS, endpoint_id)
    serve_on_fixture_route(
        monkeypatch, "fixture/tinfoil-first", "tinfoil", author="fixture",
        prompt_price_microdollars_per_million_tokens=100,
        completion_price_microdollars_per_million_tokens=100,
    )
    serve_on_fixture_route(
        monkeypatch, "fixture/tinfoil-second", "tinfoil", author="fixture",
        prompt_price_microdollars_per_million_tokens=200,
        completion_price_microdollars_per_million_tokens=200,
    )
    serve_on_fixture_route(
        monkeypatch, "fixture/tinfoil-graded", "tinfoil", author="fixture",
        prompt_price_microdollars_per_million_tokens=500,
        completion_price_microdollars_per_million_tokens=500,
    )
    serve_on_fixture_route(
        monkeypatch, "fixture/chutes-ungraded", "chutes", author="fixture",
        prompt_price_microdollars_per_million_tokens=100,
        completion_price_microdollars_per_million_tokens=100,
    )
    serve_on_fixture_route(
        monkeypatch, "fixture/chutes-graded", "chutes", author="fixture",
        prompt_price_microdollars_per_million_tokens=500,
        completion_price_microdollars_per_million_tokens=500,
    )
    serve_on_fixture_route(
        monkeypatch, "fixture/chutes-graded-byok", "chutes", author="fixture",
        usage_type="BYOK",
        prompt_price_microdollars_per_million_tokens=50,
        completion_price_microdollars_per_million_tokens=50,
    )

    def candidate_ids() -> list[str]:
        return [
            model.id
            for model in routing_candidates._privacy_candidate_models(
                requirement=PRIVACY_TIER_CONFIDENTIAL,
                preferred_providers=("tinfoil",),
            )
        ]

    monkeypatch.setattr(routing_candidates, "GRADE_MEMBERS", {})
    assert candidate_ids() == [
        "fixture/tinfoil-first",
        "fixture/tinfoil-second",
        "fixture/tinfoil-graded",
        "fixture/chutes-ungraded",
        "fixture/chutes-graded",
        "fixture/chutes-graded-byok",
    ]

    monkeypatch.setattr(
        routing_candidates,
        "GRADE_MEMBERS",
        {"top": ("fixture/tinfoil-graded", "fixture/chutes-graded", "fixture/chutes-graded-byok")},
    )
    assert candidate_ids() == [
        "fixture/tinfoil-first",
        "fixture/tinfoil-second",
        "fixture/tinfoil-graded",
        "fixture/chutes-graded",
        "fixture/chutes-ungraded",
        "fixture/chutes-graded-byok",
    ]
