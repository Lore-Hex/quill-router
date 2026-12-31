"""Trusted is an operator allowlist AND Confidential, never a soft preference."""

from dataclasses import replace
from itertools import permutations, product

import pytest
from bs4 import BeautifulSoup
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.lifecycle_clock import catalog_predates
from trusted_router.catalog import (
    MODEL_ENDPOINTS,
    MODELS,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    PROVIDERS,
    TRUSTED_MODEL_ID,
    TRUSTED_PROVIDER_SLUGS,
    Model,
    ModelEndpoint,
    endpoint_meets_privacy_requirement,
    endpoint_privacy_tier,
    model_provider_privacy_tier,
    model_to_openrouter_shape,
    provider_privacy_tier,
    provider_to_openrouter_shape,
)
from trusted_router.config import Settings
from trusted_router.provider_contracts import (
    MAPLE_UNCENSORED_1214_MODEL_ID,
    MAPLE_UNCENSORED_1214_NATIVE_ID,
)
from trusted_router.provider_lifecycle import MAPLE_INKLING_UNCENSORED_RETIREMENT_AT
from trusted_router.routing import (
    chat_route_endpoint_candidates,
    provider_route_preferences,
    resolve_model_alias,
)
from trusted_router.routing_snapshot import live_requested_models


@pytest.fixture
def pinned_model(monkeypatch: pytest.MonkeyPatch) -> str:
    model_id = "test/trusted-fixture"
    monkeypatch.setitem(MODELS, model_id, Model(
        id=model_id, name="Trusted fixture", provider="tinfoil",
        context_length=128_000, prepaid_available=True,
    ))
    for slug in ("tinfoil", "privatemode", "phala", "openai"):
        # Even an otherwise Confidential third operator cannot enter Trusted.
        monkeypatch.setitem(PROVIDERS, slug, replace(
            PROVIDERS[slug], provider_confidential_compute=True,
            provider_e2ee=True, provider_zero_data_retention=True,
        ))
        endpoint = ModelEndpoint(
            id=f"{model_id}@{slug}/prepaid", model_id=model_id, provider=slug,
            usage_type="Credits", upstream_id="phala/fixture" if slug == "phala" else "fixture",
            prompt_price_microdollars_per_million_tokens=1_000_000,
            completion_price_microdollars_per_million_tokens=2_000_000,
        )
        monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)
    return model_id


@pytest.mark.parametrize("spelling", ["open", "Open", "standard", "any"])
def test_open_is_the_unchanged_baseline(spelling) -> None:
    assert provider_route_preferences({"provider": {"min_privacy": spelling}}) == provider_route_preferences({})


@pytest.mark.parametrize("alias", [TRUSTED_MODEL_ID, "nyte/trusted"])
@pytest.mark.parametrize("preferences", [{}, {"min_privacy": "any"}, {"min_privacy": "open"}, {"order": ["openai", "phala"]}])
def test_alias_never_routes_outside_trusted(alias, preferences) -> None:
    candidates = chat_route_endpoint_candidates({"model": alias, "provider": preferences}, Settings())
    assert candidates
    assert {endpoint.provider for _, endpoint in candidates} <= TRUSTED_PROVIDER_SLUGS
    assert all(endpoint_meets_privacy_requirement(e, PRIVACY_TIER_TRUSTED) for _, e in candidates)


@pytest.mark.parametrize("models", list(permutations(["nyte/trusted", "trustedrouter/e2e", "test/trusted-fixture"])))
def test_fallback_order_cannot_dilute_trusted(pinned_model, models) -> None:
    candidates = chat_route_endpoint_candidates({"models": list(models)}, Settings())
    assert candidates
    assert {e.provider for _, e in candidates} <= TRUSTED_PROVIDER_SLUGS


def test_specific_model_can_require_trusted(pinned_model) -> None:
    candidates = chat_route_endpoint_candidates({
        "model": pinned_model, "provider": {"min_privacy": "trusted"},
    }, Settings())
    assert {e.provider for _, e in candidates} == {"tinfoil", "privatemode"}


@pytest.mark.parametrize("alias", ["verified", "confidential", "e2e", "e2ee", "trusted"])
def test_confidential_with_maple_only_selects_only_the_reviewed_workload(alias) -> None:
    candidates = chat_route_endpoint_candidates({
        "model": MAPLE_UNCENSORED_1214_MODEL_ID,
        "provider": {"only": ["maple"], "min_privacy": alias, "allow_fallbacks": False},
    }, Settings())
    assert {(e.provider, e.model_id, e.upstream_id, e.usage_type) for _, e in candidates} == {
        ("maple", MAPLE_UNCENSORED_1214_MODEL_ID, MAPLE_UNCENSORED_1214_NATIVE_ID, "Credits"),
    }


@pytest.mark.parametrize("alias", ["verified", "confidential", "e2e", "e2ee"])
def test_unverified_endpoint_never_satisfies_alias(alias, pinned_model, monkeypatch) -> None:
    monkeypatch.setitem(PROVIDERS, "tinfoil", replace(PROVIDERS["tinfoil"], provider_e2ee=False))
    with pytest.raises(HTTPException):
        chat_route_endpoint_candidates({
            "model": pinned_model,
            "provider": {"only": ["tinfoil"], "min_privacy": alias, "allow_fallbacks": False},
        }, Settings())


@pytest.mark.parametrize("provider", [
    {"only": ["openai"]}, {"only": ["phala"]},
    {"order": ["openai"], "allow_fallbacks": False},
    {"only": ["confidential-ai"]}, {"ignore": sorted(TRUSTED_PROVIDER_SLUGS)},
])
def test_conflicting_provider_filter_fails_closed(provider) -> None:
    with pytest.raises(HTTPException):
        chat_route_endpoint_candidates({"model": "nyte/trusted", "provider": provider}, Settings())


@pytest.mark.parametrize("slug", ["tinfoil", "privatemode"])
@pytest.mark.parametrize("compute,e2ee,zdr", list(product([True, False, None], repeat=3)))
def test_trusted_operator_still_requires_every_confidential_property(
    monkeypatch, slug, compute, e2ee, zdr,
) -> None:
    monkeypatch.setitem(PROVIDERS, slug, replace(
        PROVIDERS[slug], provider_confidential_compute=compute, provider_e2ee=e2ee,
        provider_zero_data_retention=zdr, prepaid_zero_data_retention=False,
    ))
    endpoint = ModelEndpoint(id="test", model_id="test/model", provider=slug, usage_type="Credits")
    expected = compute is True and e2ee is True and zdr is True
    assert endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_TRUSTED) is expected
    assert (endpoint_privacy_tier(endpoint) == PRIVACY_TIER_TRUSTED) is expected
    assert (provider_privacy_tier(PROVIDERS[slug]) == PRIVACY_TIER_TRUSTED) is expected


@pytest.mark.parametrize("model", [
    "deepseek/deepseek-v4.1-flash-1214", MAPLE_UNCENSORED_1214_MODEL_ID,
    *(("benthecarman/inkling-2-small-uncensored",) if catalog_predates(MAPLE_INKLING_UNCENSORED_RETIREMENT_AT) else ()),
])
def test_maple_trusted_requires_exact_credits_route_and_all_three_privacy_facts(monkeypatch, model) -> None:
    from trusted_router.gateway_confidential_routes import gateway_supports_floor

    ep = MODEL_ENDPOINTS[f"{model}@maple/prepaid"]
    assert gateway_supports_floor(ep, {PRIVACY_TIER_TRUSTED})
    assert endpoint_privacy_tier(ep) == PRIVACY_TIER_TRUSTED
    for changed in (
        replace(ep, id="different"), replace(ep, usage_type="BYOK"),
        replace(ep, upstream_id=None), replace(ep, upstream_id="other"),
        replace(ep, input_modalities=("text", "image")),
    ):
        assert not gateway_supports_floor(changed, {PRIVACY_TIER_TRUSTED})
        assert not endpoint_meets_privacy_requirement(changed, PRIVACY_TIER_TRUSTED)
    provider = PROVIDERS["maple"]
    for changed_provider in (
        replace(provider, provider_e2ee=False), replace(provider, provider_confidential_compute=None),
        replace(provider, prepaid_zero_data_retention=False),
    ):
        monkeypatch.setitem(PROVIDERS, "maple", changed_provider)
        assert not endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_TRUSTED)
        assert not endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_CONFIDENTIAL)


def test_empty_trusted_pool_never_falls_back_to_other_confidential_providers(monkeypatch) -> None:
    for slug in TRUSTED_PROVIDER_SLUGS:
        monkeypatch.setitem(PROVIDERS, slug, replace(
            PROVIDERS[slug], provider_e2ee=False,
        ))
    with pytest.raises(HTTPException):
        chat_route_endpoint_candidates({
            "model": "nyte/trusted", "models": ["trustedrouter/e2e", "trustedrouter/auto"],
        }, Settings())


@pytest.mark.live_catalog
def test_catalog_and_snapshot_publish_the_same_trusted_contract() -> None:
    assert resolve_model_alias("nyte/trusted") == TRUSTED_MODEL_ID
    payload = model_to_openrouter_shape(MODELS[TRUSTED_MODEL_ID])
    tr = payload["trustedrouter"]
    assert "nyte/trusted" in tr["aliases"]
    assert tr["route_kind"] == "trusted_pool"
    assert tr["required_provider_slugs"] == ["tinfoil", "privatemode", "maple"]
    assert tr["required_privacy_tier"] == PRIVACY_TIER_TRUSTED
    snapshot_model = next(m for m in live_requested_models(Settings()) if m.id == TRUSTED_MODEL_ID)
    assert snapshot_model.overrides.privacy_requirements == (PRIVACY_TIER_TRUSTED,)
    assert snapshot_model.expands_to
    for slug, provider in PROVIDERS.items():
        assert provider_to_openrouter_shape(provider)["trusted_provider"] is (slug in TRUSTED_PROVIDER_SLUGS)


@pytest.mark.live_catalog
def test_all_catalog_trusted_endpoints_are_also_confidential() -> None:
    for endpoint in MODEL_ENDPOINTS.values():
        reviewed = endpoint.provider in TRUSTED_PROVIDER_SLUGS or (
            (endpoint.id, endpoint.upstream_id, endpoint.model_id) in {
                ("hixtube/peanut@trustedrouter/prepaid", "vertex-0.6-15m-instruct-q4-0", "hixtube/peanut"),
                ("hixtube/walnut@trustedrouter/prepaid", "nkthebass/tinybrainbot-53m-a9m-hybrid-instruct-pure-q4-0", "hixtube/walnut"),
            }
            and endpoint.provider == "trustedrouter"
            and endpoint.usage_type == "Credits" and endpoint.input_modalities == ("text",)
        )
        expected = reviewed and endpoint_meets_privacy_requirement(
            endpoint, PRIVACY_TIER_CONFIDENTIAL,
        )
        assert endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_TRUSTED) is expected


def test_catalog_does_not_promise_best_route_by_default(pinned_model) -> None:
    tr = model_to_openrouter_shape(MODELS[pinned_model])["trustedrouter"]
    assert tr["available_privacy_tier"] == PRIVACY_TIER_TRUSTED
    assert tr["default_min_privacy_tier"] == 0
    assert tr["privacy_tier_scope"] == "available_route"
    trusted = model_to_openrouter_shape(MODELS[TRUSTED_MODEL_ID])["trustedrouter"]
    assert trusted["default_min_privacy_tier"] == PRIVACY_TIER_TRUSTED


def test_catalog_does_not_promote_unreviewed_advisor_to_trusted() -> None:
    tr = model_to_openrouter_shape(MODELS["parasail/liberty-2.0"])["trustedrouter"]
    assert tr["available_privacy_tier"] is None
    assert tr["privacy_tier_scope"] == "not_established"
    assert tr["privacy_tier"] == tr["default_min_privacy_tier"] == 0


def test_a_declared_tier_cannot_replace_missing_technical_evidence(monkeypatch) -> None:
    from trusted_router.catalog_data import (
        _MODEL_PROVIDER_PRIVACY_OVERRIDES,
        ModelProviderPrivacyOverride,
    )

    monkeypatch.setitem(_MODEL_PROVIDER_PRIVACY_OVERRIDES, ("test/model", "tinfoil"),
        ModelProviderPrivacyOverride(privacy_tier=PRIVACY_TIER_TRUSTED,
            provider_zero_data_retention=False, provider_e2ee=False))
    assert model_provider_privacy_tier("test/model", "tinfoil") < PRIVACY_TIER_CONFIDENTIAL


def test_public_labels_and_docs(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/providers").text, "html.parser")
    trusted = {
        card["data-provider-id"] for card in soup.select("[data-provider-row]")
        if card.select('[data-privacy="trusted"]')
    }
    assert trusted == {"tinfoil", "privatemode", "maple"}
    maple = soup.select_one('[data-provider-id="maple"] [data-privacy="trusted"]')
    assert "select routes" in maple.get_text()
    assert "Inkling 2 Small Uncensored routes qualify" in client.get("/providers/maple").text
    assert soup.select_one('select[data-provider-privacy] option[value="trusted"]')
    assert {card["data-provider-id"] for card in soup.select('[data-trusted="true"]')} == trusted
    filtered = BeautifulSoup(client.get("/models?filter=trusted").text, "html.parser")
    assert filtered.select_one('input[data-privacy-option][value="trusted"][checked]')
    assert filtered.select('[data-privacy="trusted"]')
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert 'id="trusted-tier"' in docs.text
    assert "nyte/trusted" in docs.text
    assert "separate from hardware attestation" in docs.text
    assert client.get("/models/trustedrouter/trusted").status_code == 200


def test_trusted_disallows_unqualified_search_processors() -> None:
    from trusted_router.routes.internal.gateway import (
        _is_web_search_restricted_model,
        _is_web_search_restricted_provider,
    )

    assert _is_web_search_restricted_model("nyte/trusted")
    assert _is_web_search_restricted_model(TRUSTED_MODEL_ID)
    assert _is_web_search_restricted_model("nyte/trusted:online")
    assert _is_web_search_restricted_model("trustedrouter/auto", ["nyte/trusted"])
    assert _is_web_search_restricted_provider({"min_privacy": "trusted"})
