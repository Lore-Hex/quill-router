"""POST /v1/decide: decision models in the catalog and on gateway authorize.

Two kinds of model answer the route. A HOSTED decision model (TypeSafe AI's Jev,
at TypeSafe's own API, its only host) is its own catalog
entry: no chat, input-only pricing. A NATIVE decision model is an ordinary chat model the attested gateway
drives with strict structured output; it keeps its chat entry and authorizes as
chat, pinned to one provider.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from tests.fixture_routes import bypass_catalog_caches, serve_on_fixture_route
from tests.pinned_manifests import TYPESAFE_JEV
from tests.provider_holds import assert_still_served
from trusted_router.catalog import (
    MODELS,
    NATIVE_DECISION_MODEL_IDS,
    PROVIDERS,
    endpoints_for_model,
    model_to_openrouter_shape,
)
from trusted_router.catalog_data import (
    DECIDE_PATH,
    GEV_1_0_MODEL_ID,
    MEV_1_0_MODEL_ID,
    NAMED_DECISION_MODEL_PROVIDERS,
    NAMED_DECISION_MODELS,
    NATIVE_DECISION_MODEL_PROVIDERS,
    OEV_1_0_MODEL_ID,
    PRIVATE_PROXY_MODEL_TARGETS,
    TREV_1_0_MODEL_ID,
    ZEV_1_0_MODEL_ID,
    Model,
    ModelEndpoint,
)
from trusted_router.catalog_privacy import endpoint_stores_content, endpoint_zero_data_retention
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.provider_contracts import PREPAID_PROVIDER_HOLD_REASONS
from trusted_router.provider_lifecycle import (
    BASETEN_DECEMBER_2026_RETIREMENT_AT,
    FIREWORKS_SEPTEMBER_2026_RETIREMENT_AT,
    provider_model_retired,
)
from trusted_router.routing import decide_route_endpoint_candidates
from trusted_router.storage import STORE, InMemoryStore

JEV = "typesafe-ai/jev"
NAMED_IDS = [named.id for named in NAMED_DECISION_MODELS]
AUTHORIZE = "/v1/internal/gateway/authorize"


JEV_HOSTS = [("typesafe", "jev-latest")]


def _jev_built_from_its_pinned_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Model:
    """Jev as the catalog builds it from TypeSafe's pinned row, whatever TypeSafe
    lists today; its relay is then priced at the spec's checked-in cost."""
    from trusted_router import catalog_ingest

    (tmp_path / "typesafe.json").write_text(
        json.dumps({"provider": "typesafe", "price_scale": "microdollars_per_million", "models": [TYPESAFE_JEV]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    return catalog_ingest._decision_models()[JEV]


def _serve_jev_as_built(monkeypatch: pytest.MonkeyPatch, model: Model | None = None) -> None:
    """Jev's routes as the builder makes them from its spec: the vendor's only.
    The catalog drops a route whose host's manifest goes dark, and TypeSafe
    delisting Jev must not fail a rule about what the spec builds or how a
    request for Jev routes. Whether the host still serves it is
    test_every_decision_spec_route_is_still_served, a provider_health check."""
    from trusted_router import catalog, catalog_ingest

    model = model or catalog.MODELS.get(JEV) or catalog_ingest._decision_models()[JEV]
    monkeypatch.setitem(catalog.MODELS, JEV, model)
    for endpoint in (
        catalog_ingest._endpoint(model, usage_type="Credits"),
        *catalog_ingest._decision_fallback_endpoints({JEV: model}).values(),
    ):
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint.id, endpoint)


def _expected_active_chain(model_id: str) -> tuple[str, ...]:
    """The name's chain without the hosts whose reviewed retirement of its
    backing model has taken effect. A reviewed retirement removes one host,
    not the named checkpoint (Together's Llama 3.3 70B on 2026-10-22;
    SambaNova's, delisted, on 2026-11-26), and neither does a reviewed hold on
    the whole provider (W&B's rejected key, 2026-12-19). A host missing without
    either must still fail the provider_health contracts that read this."""
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    return tuple(
        host for host in NAMED_DECISION_MODEL_PROVIDERS[model_id]
        if not provider_model_retired(host, backing) and host not in PREPAID_PROVIDER_HOLD_REASONS
    )


def _every_host_is_held(model_id: str) -> bool:
    """We hold every provider on the name's chain on purpose (Inception shut
    down on 2026-12-29, and it was mev-1.0's only host). The name is then known
    to be down, and the hourly check must not report it again."""
    return all(host in PREPAID_PROVIDER_HOLD_REASONS for host in NAMED_DECISION_MODEL_PROVIDERS[model_id])


def _serving_chain(model_id: str) -> tuple[str, ...]:
    """The chain hosts serving the name's backing model today, in chain order."""
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    serving = {endpoint.provider for endpoint in endpoints_for_model(backing) if not endpoint.is_byok}
    return tuple(host for host in NAMED_DECISION_MODEL_PROVIDERS[model_id] if host in serving)


# The catalog is rebuilt hourly from provider feeds, and a host can drop a
# backing model without notice: DeepInfra dropped gemma-4-e4b-it, gemmev-1.0's
# only host, on 2026-09-28. A name is then not in the catalog at all (the
# registry adds a name exactly when its backing model is present; pinned by
# test_a_name_is_in_the_catalog_exactly_when_its_backing_model_is), and a name
# whose chain hosts are all gone answers 503. The product rules below hold for
# every name the catalog carries (PRESENT), or, for routing, every name a chain
# host still serves (OFFERED). Whether each name is still served is a
# provider_health check: it alerts without holding up the hourly price refresh.
PRESENT_NAMED_IDS = [named.id for named in NAMED_DECISION_MODELS if named.id in MODELS]
OFFERED_NAMED_IDS = [model_id for model_id in PRESENT_NAMED_IDS if _serving_chain(model_id)]
PRESENT_NATIVE_IDS = [model_id for model_id in NATIVE_DECISION_MODEL_IDS if model_id in MODELS]


def test_jev_is_an_input_only_decision_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    model = _jev_built_from_its_pinned_row(monkeypatch, tmp_path)
    assert model.supports_decide and not model.supports_chat and not model.supports_embeddings
    assert model.provider == "typesafe"
    assert model.upstream_id == "jev-latest"
    assert model.prompt_price_microdollars_per_million_tokens == 44_310  # $0.042 per million, plus 5.5%
    assert model.completion_price_microdollars_per_million_tokens == 0
    assert all(
        tier.completion_price_microdollars_per_million_tokens == 0 for tier in model.price_tiers
    )


def test_jev_runs_at_its_vendor_with_the_relay_as_a_priced_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _serve_jev_as_built(monkeypatch, _jev_built_from_its_pinned_row(monkeypatch, tmp_path))
    endpoints = endpoints_for_model(JEV)
    # Each host is called by ITS name for the model: the vendor's alias is not
    # the relay's id, and sending one to the other is a 404 on every request.
    assert [(e.provider, e.upstream_id) for e in endpoints] == JEV_HOSTS
    for endpoint in endpoints:
        assert endpoint.usage_type == "Credits" and not endpoint.is_byok
        # The host that serves a request bills it, so EACH endpoint carries a
        # real input price and meters no output: TypeSafe's pinned $0.042 per
        # million, and the relay's checked-in $0.042, each plus 5.5%.
        assert endpoint.prompt_price_microdollars_per_million_tokens == 44_310, endpoint.id
        assert endpoint.completion_price_microdollars_per_million_tokens == 0, endpoint.id
        assert not PROVIDERS[endpoint.provider].supports_chat
        assert not PROVIDERS[endpoint.provider].supports_byok
    # No ZDR is configured on our TypeSafe account; the catalog must not claim it.
    assert not PROVIDERS["typesafe"].provider_zero_data_retention
    assert not PROVIDERS["typesafe"].prepaid_zero_data_retention


def test_every_decision_fallback_route_became_an_endpoint() -> None:
    # A fallback on a provider missing from PROVIDERS or the prepaid set is
    # skipped by the builder. Silently losing the failover is the failure this
    # guards: the vendor has an outage and there is nowhere to go.
    from trusted_router import catalog_ingest
    from trusted_router.catalog_data import _DECISION_SPECS, GATEWAY_PREPAID_PROVIDER_SLUGS

    models = catalog_ingest._decision_models()
    built = catalog_ingest._decision_fallback_endpoints(models)
    for spec in _DECISION_SPECS:
        # The vendor's own route is built only for a known prepaid provider.
        assert spec["id"] in models, spec["id"]
        assert spec["provider"] in PROVIDERS and spec["provider"] in GATEWAY_PREPAID_PROVIDER_SLUGS
        if spec["id"] == "microsoft/microsoft-decision-1":
            # Azure is the only verified direct host for this preview. Never
            # substitute a different model or a relay as implicit failover.
            assert spec["provider"] == "azure" and spec["fallback_routes"] == ()
        elif spec["id"] == JEV:
            # TypeSafe only, by decision (2026-10-22): the Vercel relay served
            # three requests in a month and put `state` through a second third
            # party. A relay coming back has to be a new decision, not a drift.
            assert spec["provider"] == "typesafe" and spec["fallback_routes"] == ()
        else:
            assert spec["fallback_routes"], f"{spec['id']} has no failover host"
        served = {(e.provider, e.upstream_id) for e in built.values() if e.model_id == spec["id"]}
        for route in spec["fallback_routes"]:
            assert (route["provider"], route["upstream_id"]) in served, route


@pytest.mark.provider_health
def test_every_decision_spec_route_is_still_served() -> None:
    """Each host still serves its hosted decision model today. A host whose
    manifest goes dark drops its route, and a vendor left without its relay has
    nowhere to fail over. Alerts without holding up the hourly price refresh."""
    from trusted_router.catalog_data import _DECISION_SPECS

    for spec in _DECISION_SPECS:
        served = {(e.provider, e.upstream_id) for e in endpoints_for_model(spec["id"])}
        assert (spec["provider"], spec["upstream_id"]) in served, spec["id"]
        for route in spec["fallback_routes"]:
            assert (route["provider"], route["upstream_id"]) in served, route


@pytest.mark.live_catalog
def test_public_shape_marks_hosted_and_native_decision_models() -> None:
    shape: dict[str, Any] = model_to_openrouter_shape(MODELS[JEV])
    assert shape["architecture"]["modality"] == "text->decision"
    assert shape["trustedrouter"]["supports_decide"] is True
    assert shape["pricing"]["completion"] == "0"
    for model_id in PRESENT_NATIVE_IDS:
        native: dict[str, Any] = model_to_openrouter_shape(MODELS[model_id])
        assert native["trustedrouter"]["supports_decide"] is True, model_id
        # A NAME answers /v1/decide only, so that is what it advertises; the
        # chat model behind it is still a chat model under its own id.
        assert native["trustedrouter"]["supports_chat"] is (model_id not in NAMED_IDS), model_id
    ordinary = next(
        m for m in MODELS.values() if m.supports_chat and m.id not in NATIVE_DECISION_MODEL_IDS
    )
    ordinary_shape: dict[str, Any] = model_to_openrouter_shape(ordinary)
    assert ordinary_shape["trustedrouter"]["supports_decide"] is False


def test_every_native_decision_model_has_a_pinned_provider() -> None:
    assert set(NATIVE_DECISION_MODEL_PROVIDERS) == set(NATIVE_DECISION_MODEL_IDS)


def test_a_name_is_in_the_catalog_exactly_when_its_backing_model_is() -> None:
    # The rules below run over the names the catalog carries. A registry that
    # dropped a name whose backing model is still here would otherwise only
    # shrink their parameter lists.
    for named in NAMED_DECISION_MODELS:
        assert (named.id in MODELS) == (named.backing_model_id in MODELS), named.id


@pytest.mark.provider_health
def test_every_native_decision_model_has_a_prepaid_route_on_its_unretired_chain() -> None:
    """Named models and their bare backing IDs share the gateway's tuned
    host chains. An announced retirement may advance to the existing next
    host, but an unannounced loss still fails this availability contract. A
    host on the refresh's timed hold, which ends by itself, is a warning as
    long as another host of the chain serves the model.

    Live provider state: provider-catalog-health.yml reports it hourly, and the
    price refresh does not wait on it (a host delisting a model must not stop
    every other provider's prices from publishing)."""
    for model_id, provider in NATIVE_DECISION_MODEL_PROVIDERS.items():
        assert model_id in MODELS, f"{model_id} is not in the catalog: its model lost every route"
        assert MODELS[model_id].supports_chat, model_id
        backing = PRIVATE_PROXY_MODEL_TARGETS.get(model_id, model_id)
        providers = {
            e.provider for e in endpoints_for_model(backing)
            if not e.is_byok and e.usage_type == "Credits"
        }
        named_id = next((
            named.id for named in NAMED_DECISION_MODELS
            if model_id in (named.id, named.backing_model_id)
        ), None)
        if named_id is not None and _every_host_is_held(named_id):
            assert not providers, f"{model_id} is still sold through a held provider"
            continue
        expected = _expected_active_chain(named_id) if named_id is not None else (provider,)
        # A host whose reviewed retirement of the backing model has taken
        # effect has announced its loss (e.g. Together's Llama 3.3 70B, 2026-10-22).
        expected = tuple(
            host for host in expected if not provider_model_retired(host, backing)
        )
        assert expected, f"{model_id} has no unretired host left on its chain"
        for host in expected:
            if host not in providers:
                assert_still_served(f"{backing}@{host}/prepaid", timed_hold_only=True)
        assert set(expected) & providers, f"{model_id} has no host serving on its chain {expected}"


def test_the_named_models_are_the_eight_people_were_promised() -> None:
    # Public model ids are forever once someone hardcodes one. The exceptions
    # on record: mev-1.0 meant Gemma 4 E4B for a few hours on 2026-09-20, before
    # Joseph gave the name to Mercury 2 and Gemma became gemmev-1.0. And on
    # 2026-09-28 DeepInfra, gemmev-1.0's only host, dropped Gemma 4 E4B; Joseph
    # moved the name to Gemma 4 26B A4B rather than ship gemmev-1.1. On
    # 2026-10-27, with Inception (its only host) retiring Mercury 2 on
    # 2026-11-15, Joseph moved mev-1.0 to Mercury 3 the same way. On
    # 2026-11-25, with Baseten (its last host) retiring GLM 5.2 Fast on
    # 2026-12-24, Joseph moved zev-1.0 to GLM 5.3 Fast, the successor Baseten
    # names, on the same Fireworks-then-Baseten chain. Otherwise do
    # not do that to a name with traffic: ship a new name or a new version.
    assert [(named.id, named.backing_model_id) for named in NAMED_DECISION_MODELS] == [
        ("trustedrouter/trev-1.0", "openai/gpt-oss-120b"),
        ("trustedrouter/mev-1.0", "inception/mercury-3"),
        ("trustedrouter/zev-1.0", "z-ai/glm-5.3-fast"),
        ("trustedrouter/lev-1.0", "meta-llama/llama-3.3-70b-instruct"),
        ("trustedrouter/gev-1.0", "google/gemini-3.1-flash-lite"),
        ("trustedrouter/dev-1.0", "deepseek/deepseek-v4.1-flash"),
        ("trustedrouter/oev-1.0", "openai/gpt-oss-20b"),
        ("trustedrouter/gemmev-1.0", "google/gemma-4-26b-a4b-it"),
    ]
    assert {named.id: named.chain for named in NAMED_DECISION_MODELS if len(named.chain) > 1} == {
        "trustedrouter/trev-1.0": ("cerebras", "sambanova", "fireworks", "together"),
        "trustedrouter/zev-1.0": ("fireworks", "baseten"),
        "trustedrouter/lev-1.0": ("wandb", "parasail", "io-net"),
        "trustedrouter/dev-1.0": ("wafer", "deepinfra", "wandb"),
        "trustedrouter/gemmev-1.0": ("nextbit", "wandb", "io-net"),
    }
    trev_chain = NAMED_DECISION_MODEL_PROVIDERS[TREV_1_0_MODEL_ID]
    assert trev_chain[0] == "cerebras"
    assert len(trev_chain) >= 3, "Cerebras is heavily rate limited; trev needs real fallbacks"


@pytest.mark.parametrize("model_id", OFFERED_NAMED_IDS)
def test_a_named_decision_model_is_priced_from_its_host_chain(model_id: str) -> None:
    named = MODELS[model_id]
    backing = MODELS[PRIVATE_PROXY_MODEL_TARGETS[model_id]]
    chain = NAMED_DECISION_MODEL_PROVIDERS[model_id]
    assert chain[0] == NATIVE_DECISION_MODEL_PROVIDERS[model_id]
    if backing.id in NATIVE_DECISION_MODEL_PROVIDERS:
        assert chain[0] == NATIVE_DECISION_MODEL_PROVIDERS[backing.id]
    assert named.supports_decide and named.provider == "trustedrouter" and not named.byok_available

    # Each request bills at the serving host's rate, so the honest public price
    # is the DEAREST host in the chain -- not the backing model's cheapest host.
    chain_endpoints = [
        e for e in endpoints_for_model(backing.id) if e.provider in chain and not e.is_byok
    ]
    dearest_prompt = max(e.prompt_price_microdollars_per_million_tokens for e in chain_endpoints)
    dearest_completion = max(
        e.completion_price_microdollars_per_million_tokens for e in chain_endpoints
    )
    assert named.prompt_price_microdollars_per_million_tokens == dearest_prompt
    assert named.completion_price_microdollars_per_million_tokens == dearest_completion
    assert dearest_prompt >= backing.prompt_price_microdollars_per_million_tokens
    assert len(named.price_tiers) == 1, (
        "a name has one price: its chain's, not the backing model's tiers"
    )

    shape: dict[str, Any] = model_to_openrouter_shape(named)
    # Public pricing is dollars per token; endpoint prices are microdollars
    # per million tokens. Compare live registry values, not a stale price pin.
    assert Decimal(shape["pricing"]["prompt"]) == Decimal(dearest_prompt) / 10**12
    assert Decimal(shape["pricing"]["completion"]) == Decimal(dearest_completion) / 10**12
    assert shape["architecture"]["modality"] == "text->decision"
    assert shape["trustedrouter"]["supports_decide"] is True
    public = str(shape).lower()
    backing_slug = backing.id.split("/", 1)[1].lower()
    for hidden in (backing.id.lower(), backing_slug, backing_slug.rsplit("-", 1)[0], *chain):
        assert hidden not in public, f"{hidden!r} leaked into the public entry for {model_id}"


def test_decide_resolver_accepts_only_decision_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_jev_as_built(monkeypatch)
    candidates = decide_route_endpoint_candidates({"model": JEV}, Settings(environment="test"))
    # The vendor is Jev's only host: no relay carries `state` anywhere else.
    assert [(m.id, e.provider) for m, e in candidates] == [(JEV, "typesafe")]
    with pytest.raises(Exception) as raised:  # noqa: PT011 - api_error is an HTTPException
        decide_route_endpoint_candidates(
            {"model": "openai/gpt-5.4-nano"}, Settings(environment="test")
        )
    assert getattr(raised.value, "status_code", None) == 400


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("defer_selection", [False, True])
def test_resolvers_expose_relaxed_policy_without_changing_normalized_inputs(
    hosted: bool, defer_selection: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from trusted_router.routing import chat_route_endpoint_candidates, normalize_routing_inputs

    if hosted:
        _serve_jev_as_built(monkeypatch)
    else:
        # A chat route on a host that stores content, so `deny` alone empties it.
        _serve_on_fixture_routes(monkeypatch, MEV_1_0_MODEL_ID)
    inputs = normalize_routing_inputs({
        "model": JEV if hosted else PRIVATE_PROXY_MODEL_TARGETS[MEV_1_0_MODEL_ID],
        "provider": {
            "only": ["typesafe" if hosted else "inception"],
            "data_collection": "deny",
            "allow_fallbacks": False,
        },
    }, Settings(environment="test"))
    original = replace(inputs)
    resolver = decide_route_endpoint_candidates if hosted else chat_route_endpoint_candidates
    candidates = resolver(inputs, defer_no_fallback_selection=defer_selection)
    assert isinstance(candidates, list)
    assert len(candidates) == 1
    assert candidates.effective_preferences == replace(inputs.preferences, data_collection=None)
    assert inputs.preferences.data_collection == "deny"
    assert inputs == original


def _assert_no_financial_side_effects() -> None:
    store = cast(InMemoryStore, STORE)
    assert not store.api_keys.reservations
    assert not store.api_keys.gateway_authorizations


def _seed_key() -> Any:
    user = STORE.ensure_user("decide@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    STORE.credit_workspace_once(workspace.id, 50_000_000, "seed")
    _raw, key = STORE.create_api_key(
        workspace_id=workspace.id, name="decide", creator_user_id=user.id
    )
    return key


async def _authorize(body: dict[str, Any]) -> httpx.Response:
    # create_app resets the store, so the key is seeded afterwards.
    app = create_app(
        Settings(environment="test", internal_gateway_token=None), init_observability=False
    )
    body = {**body, "api_key_hash": _seed_key().hash}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(AUTHORIZE, json=body)


@pytest.mark.asyncio
async def test_gateway_authorizes_the_hosted_decision_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_jev_as_built(monkeypatch)
    response = await _authorize(
        {
            "model": JEV,
            "route_type": "decide",
            "estimated_input_tokens": 400,
            "max_output_tokens": 1,
        }
    )
    assert response.status_code == 200, response.text
    payload = response.json()["data"] if "data" in response.json() else response.json()
    assert payload["provider"] == "typesafe"
    assert payload["model"] == JEV
    # The gateway walks this list; Jev's is the vendor alone, with the
    # upstream id the vendor understands.
    assert [
        (candidate["provider"], candidate["upstream_model"])
        for candidate in payload["route_candidates"]
    ] == JEV_HOSTS


@pytest.mark.asyncio
async def test_jev_cannot_be_routed_through_the_retired_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_jev_as_built(monkeypatch)
    for provider in ({"order": ["vercel-ai-gateway"]}, {"only": ["vercel-ai-gateway"]}):
        response = await _authorize({
            "model": JEV,
            "route_type": "decide",
            "estimated_input_tokens": 400,
            "max_output_tokens": 1,
            "provider": provider,
        })
        assert response.status_code == 400, response.text
        assert "Unknown provider" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (None, ["typesafe"]),
        ({"order": ["typesafe"]}, ["typesafe"]),
        ({"only": ["typesafe"]}, ["typesafe"]),
    ],
)
async def test_jev_host_order_follows_the_default_then_the_caller(
    provider: dict[str, Any] | None, expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_jev_as_built(monkeypatch)
    body: dict[str, Any] = {
        "model": JEV,
        "route_type": "decide",
        "estimated_input_tokens": 400,
        "max_output_tokens": 1,
    }
    if provider is not None:
        body["provider"] = provider
    response = await _authorize(body)
    assert response.status_code == 200, response.text
    payload = response.json().get("data", response.json())
    assert [c["provider"] for c in payload["route_candidates"]] == expected
    assert payload["provider"] == expected[0]


@pytest.mark.asyncio
async def test_native_decision_request_authorizes_as_chat_on_the_pinned_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    response = await _authorize(
        {
            "model": "openai/gpt-oss-20b",
            "route_type": "decide",
            "provider": {"only": ["deepinfra"], "allow_fallbacks": False},
            "estimated_input_tokens": 400,
            "max_output_tokens": 600,
        }
    )
    assert response.status_code == 200, response.text
    payload = response.json()["data"] if "data" in response.json() else response.json()
    assert payload["provider"] == "deepinfra"


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", [JEV, TREV_1_0_MODEL_ID, *(["microsoft/microsoft-decision-1"] if "microsoft/microsoft-decision-1" in MODELS else [])])
@pytest.mark.parametrize("route_type", ["chat.completions", "responses", "embeddings", None])
async def test_a_decision_model_answers_only_the_decide_route(
    model_id: str, route_type: str | None
) -> None:
    """Jev has no chat surface, and trev-1.0 over chat would silently be a plain
    alias for its backing model on the cheapest host -- not what the name sells."""
    body: dict[str, Any] = {
        "model": model_id,
        "estimated_input_tokens": 10,
        "max_output_tokens": 10,
    }
    if route_type is not None:
        body["route_type"] = route_type
    response = await _authorize(body)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "model_not_supported"
    assert f"POST {DECIDE_PATH}" in response.json()["error"]["message"]


async def _named_candidates(model_id: str, provider: dict[str, Any] | None) -> list[str]:
    body: dict[str, Any] = {
        "model": model_id,
        "route_type": "decide",
        "estimated_input_tokens": 480,
        "max_output_tokens": 700,
        # The attested gateway always names its region. A GCP one carries
        # every chain host, including the GCP-only credentials (W&B's).
        "region": "us-central1",
    }
    if provider is not None:
        body["provider"] = provider
    response = await _authorize(body)
    assert response.status_code == 200, response.text
    payload = response.json().get("data", response.json())
    # Billing uses the concrete model; the caller is shown the name only.
    assert payload["model"] == PRIVATE_PROXY_MODEL_TARGETS[model_id]
    assert payload["response_model"] == model_id
    assert payload["hide_public_metadata"] is True
    ordered = [payload["provider"]]
    ordered += [
        c["provider"] for c in payload.get("route_candidates", []) if c["provider"] not in ordered
    ]
    return ordered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "host"),
    [
        (TREV_1_0_MODEL_ID, "cerebras"),
        (ZEV_1_0_MODEL_ID, "baseten"),
        ("trustedrouter/lev-1.0", "parasail"),
    ],
)
@pytest.mark.parametrize("zdr_available", [True, False])
async def test_blog_zdr_decision_examples_never_widen_to_an_ineligible_host(
    model_id: str, host: str, zdr_available: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    _serve_on_fixture_routes(monkeypatch, model_id)
    assert PROVIDERS[host].provider_zero_data_retention is True
    if not zdr_available:
        monkeypatch.setitem(PROVIDERS, host, replace(
            PROVIDERS[host], provider_zero_data_retention=False,
            prepaid_zero_data_retention=False,
        ))
    response = await _authorize({
        "model": model_id,
        "route_type": "decide",
        "provider": {"only": [host], "min_privacy": "zdr"},
        "estimated_input_tokens": 480,
        "max_output_tokens": 700,
    })
    if zdr_available:
        assert response.status_code == 200, response.text
        payload = response.json().get("data", response.json())
        assert payload["provider"] == host
        assert payload["response_model"] == model_id
        assert {route["provider"] for route in payload["route_candidates"]} == {host}
    else:
        assert response.status_code == 400, response.text
        _assert_no_financial_side_effects()


def _serve_on_fixture_routes(
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
    hosts: tuple[str, ...] | None = None,
    upstream_ids: dict[str, str] | None = None,
) -> str:
    """Serve a name, and the chat model behind it, on fixture routes only: one
    Credits route per host, by default the name's chain. Returns the backing id.

    Routing rules hold for any catalog. The live one is rebuilt hourly from
    provider feeds, and a host can delist a backing model at any time (DeepInfra
    dropped gemmev's only one on 2026-09-28), so a rule test does not borrow
    today's routes. Retirements in provider_lifecycle still apply to these;
    pass the upstream id a retirement names in `upstream_ids`."""
    from dataclasses import replace

    from trusted_router import catalog
    from trusted_router.catalog_registry import named_decision_model

    named = next(named for named in NAMED_DECISION_MODELS if named.id == model_id)
    backing = catalog.MODELS.get(named.backing_model_id) or replace(
        next(model for model in catalog.MODELS.values() if model.supports_chat),
        id=named.backing_model_id,
        name=named.backing_model_id,
    )
    monkeypatch.setitem(catalog.MODELS, backing.id, backing)
    if model_id not in catalog.MODELS:
        monkeypatch.setitem(catalog.MODELS, model_id, named_decision_model(named, backing))
    for endpoint_id, endpoint in list(catalog.MODEL_ENDPOINTS.items()):
        if endpoint.model_id == backing.id:
            monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
    for host in hosts or named.chain:
        route = ModelEndpoint(
            id=f"{backing.id}@{host}/prepaid",
            model_id=backing.id,
            provider=host,
            usage_type="Credits",
            upstream_id=(upstream_ids or {}).get(host, f"fixture-{host}"),
            prompt_price_microdollars_per_million_tokens=1_000_000,
            completion_price_microdollars_per_million_tokens=3_000_000,
            published_prompt_price_microdollars_per_million_tokens=1_000_000,
            published_completion_price_microdollars_per_million_tokens=3_000_000,
        )
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, route.id, route)
    return backing.id


def _an_outsider(model_id: str, satisfies: Callable[[ModelEndpoint], bool]) -> str:
    """A prepaid chat host outside the name's chain whose route for its backing
    model satisfies a privacy rule, judged by the catalog's own rules."""
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    chain = NAMED_DECISION_MODEL_PROVIDERS[model_id]
    for slug, provider in sorted(PROVIDERS.items()):
        if slug in chain or not (provider.supports_prepaid and provider.supports_chat):
            continue
        probe = ModelEndpoint(
            id=f"{backing}@{slug}/prepaid", model_id=backing, provider=slug, usage_type="Credits"
        )
        if satisfies(probe):
            return slug
    raise AssertionError(f"no prepaid chat host outside {chain} satisfies {satisfies}")


def _a_host_outside(chain: tuple[str, ...]) -> str:
    return next(host for host in ("deepinfra", "together", "cerebras") if host not in chain)


def _a_served_outsider(model_id: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A host OUTSIDE the name's chain that really can serve its backing model on
    Credits. Without one, "pinned outside the chain is refused" proves nothing:
    a host that does not serve the model is refused with or without the chain
    guard (that was the case for oev and mev, and the tests passed with the
    guard removed). Where no such host exists, one is added to the catalog for
    the test."""
    from dataclasses import replace

    from trusted_router import catalog

    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    chain = NAMED_DECISION_MODEL_PROVIDERS[model_id]
    serving = [e for e in endpoints_for_model(backing) if not e.is_byok]
    outsiders = sorted({e.provider for e in serving if e.provider not in chain})
    if outsiders:
        return outsiders[0]
    host = _an_outsider(
        model_id,
        lambda route: not provider_model_retired(route.provider, route.model_id, route.upstream_id),
    )
    template = next(e for e in serving if e.provider in chain)
    added = replace(template, id=f"{backing}@{host}/prepaid", provider=host)
    # In place: routing_candidates iterates the registry's dict itself, so a
    # replacement assigned to catalog.MODEL_ENDPOINTS would never reach it.
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, added.id, added)
    return host


async def _assert_the_outsider_is_routable(model_id: str, outsider: str) -> None:
    # The control: under its OWN id the backing model routes to the outsider, so
    # a refusal under the NAME can only be the chain.
    response = await _authorize(
        {
            "model": PRIVATE_PROXY_MODEL_TARGETS[model_id],
            "route_type": "chat.completions",
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
            "provider": {"only": [outsider]},
        }
    )
    assert response.status_code == 200, response.text
    assert response.json().get("data", response.json())["provider"] == outsider


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", NAMED_IDS)
async def test_a_named_model_authorizes_on_its_chain_in_order(
    model_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_on_fixture_routes(monkeypatch, model_id)
    chain = list(NAMED_DECISION_MODEL_PROVIDERS[model_id])
    expected = list(_serving_chain(model_id))
    assert await _named_candidates(model_id, None) == expected
    # What the attested gateway sends.
    assert (
        await _named_candidates(
            model_id, {"only": chain, "order": chain, "allow_fallbacks": len(chain) > 1}
        )
        == expected
    )



@pytest.mark.asyncio
@pytest.mark.parametrize("region", [None, "eu-west-1", "uaenorth"])
async def test_a_gateway_outside_gcp_skips_wandb_and_keeps_the_chain_order(
    region: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W&B's key is on the GCP gateways only (CREDENTIAL_GATEWAY_REGIONS)."""
    chained = [model_id for model_id in NAMED_IDS if "wandb" in NAMED_DECISION_MODEL_PROVIDERS[model_id]]
    assert chained, "no named chain carries W&B; this test no longer proves anything"
    for model_id in chained:
        _serve_on_fixture_routes(monkeypatch, model_id)
        expected = [host for host in _serving_chain(model_id) if host != "wandb"]
        assert "wandb" in _serving_chain(model_id)
        body: dict[str, Any] = {
            "model": model_id,
            "route_type": "decide",
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
        }
        if region is not None:
            body["region"] = region
        response = await _authorize(body)
        if not expected:
            assert response.status_code != 200
            continue
        assert response.status_code == 200, response.text
        payload = response.json().get("data", response.json())
        assert payload["provider"] == expected[0]
        candidates = [c["provider"] for c in payload.get("route_candidates", [])]
        assert candidates == expected
        assert "wandb" not in candidates

# GLM 5.3 Fast's real upstream ids, so a provider_lifecycle retirement would
# match them if one ever named Zev's backing model.
_ZEV_UPSTREAM_IDS = {
    "fireworks": "accounts/fireworks/routers/glm-5p3-fast",
    "baseten": "zai-org/GLM-5.3-Fast",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", [ZEV_1_0_MODEL_ID, "z-ai/glm-5.3-fast"])
async def test_zev_survives_the_baseten_december_cutoff_on_its_whole_chain(
    model_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Baseten retires GLM 5.2 Fast at 2026-12-24 01:00 UTC. Zev backs onto
    GLM 5.3 Fast, which no retirement names, so it keeps Fireworks then
    Baseten before, at and after the cutoff."""
    from datetime import timedelta

    from trusted_router import provider_lifecycle

    backing = _serve_on_fixture_routes(monkeypatch, ZEV_1_0_MODEL_ID, upstream_ids=_ZEV_UPSTREAM_IDS)
    assert backing == "z-ai/glm-5.3-fast"
    cutoff = BASETEN_DECEMBER_2026_RETIREMENT_AT
    for at in (cutoff - timedelta(microseconds=1), cutoff, cutoff + timedelta(days=30)):
        monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda at=at: at)
        response = await _authorize({
            "model": model_id, "route_type": "decide",
            "estimated_input_tokens": 480, "max_output_tokens": 700,
            "provider": {"only": ["fireworks", "baseten"], "order": ["fireworks", "baseten"],
                         "allow_fallbacks": True},
        })
        assert response.status_code == 200, (at, response.text)
        payload = response.json().get("data", response.json())
        assert payload["model"] == backing
        assert payload["provider"] == "fireworks"
        assert list(dict.fromkeys(c["provider"] for c in payload["route_candidates"])) == [
            "fireworks", "baseten",
        ]


def test_zev_no_longer_depends_on_a_retiring_glm_5_2_fast_route() -> None:
    later = BASETEN_DECEMBER_2026_RETIREMENT_AT
    assert PRIVATE_PROXY_MODEL_TARGETS[ZEV_1_0_MODEL_ID] == "z-ai/glm-5.3-fast"
    assert "z-ai/glm-5.2-fast" not in NATIVE_DECISION_MODEL_PROVIDERS
    for host, upstream_id in _ZEV_UPSTREAM_IDS.items():
        assert not provider_model_retired(host, "z-ai/glm-5.3-fast", upstream_id, at=later)
    # The old backing model's routes do retire; they no longer back any name.
    assert provider_model_retired("baseten", "z-ai/glm-5.2-fast", "zai-org/GLM-5.2-Fast", at=later)
    assert provider_model_retired(
        "fireworks", "z-ai/glm-5.2-fast", "accounts/fireworks/routers/glm-5p2-fast",
        at=FIREWORKS_SEPTEMBER_2026_RETIREMENT_AT,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", NAMED_IDS)
@pytest.mark.parametrize("preference", ["none", "price", "outsider first"])
async def test_a_named_chain_cannot_be_widened_or_reordered_by_the_request(
    model_id: str, preference: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chain is enforced at authorize, not merely requested by the gateway:
    no preference may add a host or promote one over the head of the chain."""
    _serve_on_fixture_routes(monkeypatch, model_id)
    chain = list(NAMED_DECISION_MODEL_PROVIDERS[model_id])
    outsider = _a_served_outsider(model_id, monkeypatch)
    await _assert_the_outsider_is_routable(model_id, outsider)
    provider: dict[str, Any] | None = {
        "none": None,
        "price": {"sort": "price"},
        "outsider first": {"order": [outsider, chain[-1]], "allow_fallbacks": True},
    }[preference]
    ordered = await _named_candidates(model_id, provider)
    expected = list(_serving_chain(model_id))
    assert ordered == expected[: len(ordered)], ordered
    assert ordered[0] == expected[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", NAMED_IDS)
async def test_a_named_model_refuses_a_request_pinned_outside_its_chain(
    model_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`only` a host outside the chain leaves nothing to route to. Refusing is
    right; serving from outside the chain is not. Asserted on the response
    itself: this used to be an `except AssertionError` around the helper, which
    would also have swallowed a 200 that leaked the backing model."""
    _serve_on_fixture_routes(monkeypatch, model_id)
    outsider = _a_served_outsider(model_id, monkeypatch)
    await _assert_the_outsider_is_routable(model_id, outsider)
    response = await _authorize(
        {
            "model": model_id,
            "route_type": "decide",
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
            "provider": {"only": [outsider]},
        }
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "bad_request"
    assert "retry-after" not in response.headers
    _assert_no_financial_side_effects()
    assert outsider not in response.text
    assert PRIVATE_PROXY_MODEL_TARGETS[model_id] not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", NAMED_IDS)
@pytest.mark.parametrize("filter_kind", ["ignore_all", "only_then_ignore"])
async def test_excluding_every_named_host_is_not_a_retryable_outage(
    model_id: str, filter_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_on_fixture_routes(monkeypatch, model_id)
    chain = list(NAMED_DECISION_MODEL_PROVIDERS[model_id])
    preferences: dict[str, Any] = {"ignore": chain}
    if filter_kind == "only_then_ignore":
        preferences = {"only": [chain[0]], "ignore": [chain[0]]}
    response = await _authorize(
        {
            "model": model_id,
            "route_type": "decide",
            "provider": preferences,
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
        }
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "bad_request"
    assert "retry-after" not in response.headers
    _assert_no_financial_side_effects()
    assert PRIVATE_PROXY_MODEL_TARGETS[model_id] not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", OFFERED_NAMED_IDS)
async def test_byok_billing_without_a_key_is_never_a_retryable_outage(
    model_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    # mev-1.0 has no backing BYOK endpoint, so routing returns its generic
    # model_not_supported before the named-chain check. Every other name
    # reaches the chain and rejects BYOK as a request conflict: a 400 with no
    # Retry-After, and never the outage log line that pages.
    with caplog.at_level(logging.INFO, logger="trusted_router.routes.internal.gateway"):
        response = await _authorize(
            {
                "model": model_id,
                "route_type": "decide",
                "provider": {"usage": "byok"},
                "estimated_input_tokens": 480,
                "max_output_tokens": 700,
            }
        )
    assert response.status_code == 400, response.text
    assert "retry-after" not in response.headers
    _assert_no_financial_side_effects()
    assert PRIVATE_PROXY_MODEL_TARGETS[model_id] not in response.text
    assert "billing.authorize_named_chain_unavailable" not in caplog.text
    if model_id == MEV_1_0_MODEL_ID:
        assert response.json()["error"]["type"] == "model_not_supported"
        assert "billing.authorize_named_chain_filtered_by_request" not in caplog.text
    else:
        assert response.json()["error"]["type"] == "bad_request"
        assert "billing.authorize_named_chain_filtered_by_request" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preferences",
    [
        pytest.param({"usage": "byok"}, id="byok-billing-without-a-key"),
        pytest.param({"zdr": True}, id="zero-data-retention-posture"),
        pytest.param({"data_collection": "deny", "zdr": True}, id="deny-plus-zdr"),
    ],
)
@pytest.mark.parametrize("region_available", [True, False])
async def test_a_request_filter_that_strips_every_pinned_host_is_a_client_error(
    preferences: dict[str, Any], region_available: bool,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # oev-1.0 is pinned to a single Credits host that offers no zero-data-
    # retention posture. The request is incompatible even during a regional
    # outage, so a retry cannot change the answer.
    # On 2026-09-25 one new workspace's eighteen such requests were answered
    # 503 and opened "TR Gateway: billing path 5xx".
    from trusted_router import authorize_candidates

    # Routes outside the chain that DO match each filter keep the chat model
    # behind the name routable, so the refusal is the chain's: a zero-retention
    # Credits host, and a customer-key route (this workspace has no key).
    chain = NAMED_DECISION_MODEL_PROVIDERS[OEV_1_0_MODEL_ID]
    zdr_outsider = _an_outsider(
        OEV_1_0_MODEL_ID,
        lambda route: endpoint_zero_data_retention(route) is True
        and not endpoint_stores_content(route),
    )
    backing = _serve_on_fixture_routes(monkeypatch, OEV_1_0_MODEL_ID, hosts=(*chain, zdr_outsider))
    serve_on_fixture_route(monkeypatch, backing, chain[0], author="openai", usage_type="BYOK")
    monkeypatch.setattr(
        authorize_candidates, "provider_model_available_from_gateway_region", lambda *_: region_available
    )
    with caplog.at_level(logging.INFO, logger="trusted_router.routes.internal.gateway"):
        response = await _authorize(
            {
                "model": OEV_1_0_MODEL_ID,
                "route_type": "decide",
                "provider": preferences,
                "estimated_input_tokens": 480,
                "max_output_tokens": 700,
            }
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "bad_request"
    assert "chain" in response.json()["error"]["message"]
    assert "retry-after" not in response.headers
    _assert_no_financial_side_effects()
    assert PRIVATE_PROXY_MODEL_TARGETS[OEV_1_0_MODEL_ID] not in response.text
    assert "billing.authorize_named_chain_filtered_by_request" in caplog.text
    assert "billing.authorize_named_chain_unavailable" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filter_kind", "outage"),
    [
        (filter_kind, outage)
        for filter_kind in ("only", "ignore", "parameters", "price", "zdr")
        for outage in ("region", "manifest")
        # These manifest cases empty the backing resolver, which returns 400 before the chain.
        if not (outage == "manifest" and filter_kind in {"parameters", "price"})
    ],
)
async def test_an_unavailable_compatible_named_host_stays_retryable(
    outage: str, filter_kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime

    from trusted_router import authorize_candidates, catalog

    chain = NAMED_DECISION_MODEL_PROVIDERS[TREV_1_0_MODEL_ID]
    # Two outsiders keep the backing model routable when SambaNova's manifest
    # expires, so the chain check is reached: DeepInfra for the "only" case,
    # and a zero-retention host for the "zdr" case.
    zdr_outsider = _an_outsider(
        TREV_1_0_MODEL_ID, lambda route: endpoint_zero_data_retention(route) is True
    )
    backing = _serve_on_fixture_routes(
        monkeypatch, TREV_1_0_MODEL_ID, hosts=(*chain, "deepinfra", zdr_outsider)
    )
    # SambaNova is compatible but unavailable; every other pinned host is
    # excluded, including hosts added to the chain after this test was written.
    preferences: dict[str, Any] = {"usage": "credits"}
    body: dict[str, Any] = {
        "model": TREV_1_0_MODEL_ID, "route_type": "decide",
        "region": "europe-west4", "provider": preferences,
        "estimated_input_tokens": 480, "max_output_tokens": 700,
    }
    if filter_kind == "only":
        # Without an outsider, manifest expiry empties the backing resolver
        # and returns model_not_supported (400) before the named-chain check.
        assert "deepinfra" not in chain
        preferences["only"] = ["sambanova", "deepinfra"]
    elif filter_kind == "ignore":
        preferences["ignore"] = [slug for slug in chain if slug != "sambanova"]
    elif filter_kind == "parameters":
        preferences["require_parameters"] = True
        body["requested_parameters"] = ["tools"]
    elif filter_kind == "price":
        preferences["max_price"] = {"prompt": 1}
    else:
        preferences["zdr"] = True
        for slug in chain:
            monkeypatch.setitem(PROVIDERS, slug, replace(
                PROVIDERS[slug], provider_zero_data_retention=slug == "sambanova",
                prepaid_zero_data_retention=slug == "sambanova",
            ))
    for endpoint in list(catalog.MODEL_ENDPOINTS.values()):
        if endpoint.model_id != backing:
            continue
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint.id, replace(
            endpoint,
            supported_parameters=("tools",) if endpoint.provider == "sambanova" else (),
            prompt_price_microdollars_per_million_tokens=(
                500_000 if endpoint.provider == "sambanova" else 2_000_000
            ),
        ))
    response = await _authorize(body)
    assert response.status_code == 200, response.text
    assert response.json().get("data", response.json())["provider"] == "sambanova"

    with monkeypatch.context() as unavailable:
        if outage == "region":
            unavailable.setattr(
                authorize_candidates, "provider_model_available_from_gateway_region",
                lambda provider, _model, region: not (
                    provider == "sambanova" and region == "europe-west4"
                ),
            )
        else:
            for endpoint in list(catalog.MODEL_ENDPOINTS.values()):
                if endpoint.model_id == backing and endpoint.provider == "sambanova":
                    unavailable.setitem(catalog.MODEL_ENDPOINTS, endpoint.id, replace(
                        endpoint, catalog_valid_until=datetime(2000, 1, 1, tzinfo=UTC),
                    ))
        response = await _authorize(body)
        assert response.status_code == 503, response.text
        assert response.json()["error"]["type"] == "service_unavailable"
        assert response.headers["retry-after"] == "2"
        _assert_no_financial_side_effects()

    response = await _authorize(body)
    assert response.status_code == 200, response.text
    assert response.json().get("data", response.json())["provider"] == "sambanova"


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", [MEV_1_0_MODEL_ID, GEV_1_0_MODEL_ID])
async def test_relaxed_deny_named_chain_recovers_from_a_retryable_outage(
    model_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from trusted_router import authorize_candidates

    # Only the chain serves the backing model here, and its hosts store
    # content, so deny empties every route and the resolver relaxes it.
    _serve_on_fixture_routes(monkeypatch, model_id)
    body = {
        "model": model_id,
        "route_type": "decide",
        "region": "europe-west4",
        "provider": {"data_collection": "deny"},
        "estimated_input_tokens": 480,
        "max_output_tokens": 700,
    }
    response = await _authorize(body)
    assert response.status_code == 200, response.text
    provider = response.json().get("data", response.json())["provider"]
    assert provider in NAMED_DECISION_MODEL_PROVIDERS[model_id]

    caplog.clear()
    with monkeypatch.context() as unavailable, caplog.at_level(
        logging.INFO, logger="trusted_router.routes.internal.gateway"
    ):
        unavailable.setattr(
            authorize_candidates, "provider_model_available_from_gateway_region", lambda *_: False
        )
        response = await _authorize(body)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["type"] == "service_unavailable"
    assert response.headers["retry-after"] == "2"
    assert "billing.authorize_named_chain_unavailable" in caplog.text
    assert "billing.authorize_named_chain_filtered_by_request" not in caplog.text
    _assert_no_financial_side_effects()

    response = await _authorize(body)
    assert response.status_code == 200, response.text
    assert response.json().get("data", response.json())["provider"] == provider


@pytest.mark.asyncio
@pytest.mark.parametrize("region_available", [True, False])
async def test_deny_satisfied_outside_named_chain_is_not_relaxed_again(
    region_available: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from trusted_router import authorize_candidates

    # Gev's backing resolver can satisfy deny on a non-pinned host. Its pinned
    # host cannot; a diagnostic must not independently soften that policy.
    chain = NAMED_DECISION_MODEL_PROVIDERS[GEV_1_0_MODEL_ID]
    outsider = _an_outsider(GEV_1_0_MODEL_ID, lambda route: not endpoint_stores_content(route))
    _serve_on_fixture_routes(monkeypatch, GEV_1_0_MODEL_ID, hosts=(*chain, outsider))
    monkeypatch.setattr(
        authorize_candidates, "provider_model_available_from_gateway_region", lambda *_: region_available
    )
    with caplog.at_level(logging.INFO, logger="trusted_router.routes.internal.gateway"):
        response = await _authorize({
            "model": GEV_1_0_MODEL_ID,
            "route_type": "decide",
            "region": "europe-west4",
            "provider": {"data_collection": "deny"},
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
        })
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "bad_request"
    assert "retry-after" not in response.headers
    assert "billing.authorize_named_chain_filtered_by_request" in caplog.text
    assert "billing.authorize_named_chain_unavailable" not in caplog.text
    _assert_no_financial_side_effects()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", NAMED_IDS)
async def test_a_genuine_named_host_outage_stays_retryable_and_attributable(
    model_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from trusted_router import authorize_candidates

    _serve_on_fixture_routes(monkeypatch, model_id)
    monkeypatch.setattr(authorize_candidates, "provider_model_available_from_gateway_region", lambda *_: False)
    response = await _authorize(
        {
            "model": model_id,
            "route_type": "decide",
            "provider": {"only": list(NAMED_DECISION_MODEL_PROVIDERS[model_id])},
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
        }
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"]["type"] == "service_unavailable"
    assert response.headers["retry-after"] == "2"
    _assert_no_financial_side_effects()
    assert PRIVATE_PROXY_MODEL_TARGETS[model_id] not in response.text
    assert "billing.authorize_named_chain_unavailable" in caplog.text
    assert "workspace_id=" in caplog.text
    assert f"model={model_id}" in caplog.text


# Every way routing rewrites a model string before resolving it. The first
# version of the guard handled the variant suffixes and missed the dated one;
# the combinations are here because the rewrites compose.
NON_CANONICAL_SPELLINGS = [":nitro", ":floor", "-2026-09-19", "-2026-09-19:nitro"]


def test_the_spellings_above_are_all_ones_routing_actually_rewrites() -> None:
    # If routing stops rewriting one of these the tests below would pass for the
    # wrong reason (unknown model -> 400), so pin that each still resolves.
    from trusted_router.routing import canonical_model_id

    for spelling in NON_CANONICAL_SPELLINGS:
        for model_id in (*PRESENT_NAMED_IDS, JEV):
            assert canonical_model_id(model_id + spelling) == model_id, (model_id, spelling)
    for model_id in PRESENT_NAMED_IDS:
        assert canonical_model_id(model_id) == model_id


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", PRESENT_NAMED_IDS)
@pytest.mark.parametrize("suffix", NON_CANONICAL_SPELLINGS)
@pytest.mark.parametrize("route_type", ["chat.completions", "decide"])
async def test_a_routing_variant_cannot_unlock_a_named_decision_model(
    model_id: str, suffix: str, route_type: str
) -> None:
    """`trev-1.0:nitro` is not `trev-1.0` to a string comparison, so the guards
    that key on the model id never fired: the request authorized as plain chat
    on any host, and the response named the backing model."""
    response = await _authorize(
        {
            "model": model_id + suffix,
            "route_type": route_type,
            "estimated_input_tokens": 480,
            "max_output_tokens": 700,
            "provider": {"only": [_a_host_outside(NAMED_DECISION_MODEL_PROVIDERS[model_id])]},
        }
    )
    assert response.status_code == 400, response.text
    # THIS refusal, not any 400: the host named above does not serve every
    # name's chat model, and "no route matches the provider filter" is also a
    # 400 -- one the request earns with the exact-id guard removed.
    assert "exact id" in response.json()["error"]["message"], response.text
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    assert backing not in response.text
    assert backing.split("/", 1)[1] not in response.text


@pytest.mark.asyncio
async def test_a_routing_variant_cannot_unmask_any_private_proxy_model() -> None:
    # The same hole, older than trev: every private proxy keyed on the raw id.
    for model_id, backing in PRIVATE_PROXY_MODEL_TARGETS.items():
        if model_id not in MODELS:
            continue
        route_type = "decide" if MODELS[model_id].supports_decide else "chat.completions"
        for spelling in NON_CANONICAL_SPELLINGS:
            response = await _authorize(
                {
                    "model": model_id + spelling,
                    "route_type": route_type,
                    "estimated_input_tokens": 100,
                    "max_output_tokens": 100,
                }
            )
            assert response.status_code == 400, (model_id, spelling, response.text)
            assert "exact id" in response.text, (model_id, spelling, response.text)
            assert backing not in response.text, (model_id, spelling)


@pytest.mark.asyncio
async def test_a_routing_variant_in_a_fallback_array_is_still_a_private_proxy() -> None:
    response = await _authorize(
        {
            "model": "openai/gpt-oss-20b",
            "models": [TREV_1_0_MODEL_ID + ":floor"],
            "route_type": "chat.completions",
            "estimated_input_tokens": 100,
            "max_output_tokens": 100,
        }
    )
    assert response.status_code == 400, response.text
    dated = await _authorize(
        {
            "model": "openai/gpt-oss-20b",
            "models": [TREV_1_0_MODEL_ID + "-2026-09-19"],
            "route_type": "chat.completions",
            "estimated_input_tokens": 100,
            "max_output_tokens": 100,
        }
    )
    assert dated.status_code == 400, dated.text


@pytest.mark.asyncio
async def test_ordinary_models_keep_their_variants_and_dated_spellings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The refusal is for pinned models only. Everyone else's `:nitro` still works.
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    response = await _authorize(
        {
            "model": "openai/gpt-oss-20b:nitro",
            "route_type": "chat.completions",
            "estimated_input_tokens": 100,
            "max_output_tokens": 100,
        }
    )
    assert response.status_code == 200, response.text


def test_a_host_delisting_the_backing_model_never_stops_the_control_plane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chain pricing runs at import. It used to raise when the preferred host
    stopped serving the backing model, so one provider's hourly manifest refresh
    could keep the whole control plane from starting."""
    from dataclasses import replace

    from trusted_router import catalog, catalog_registry

    # Trev and the model behind it on fixture routes, one per chain host, each
    # host at its own price and the preferred one dearest, whoever serves the
    # model today.
    backing = _serve_on_fixture_routes(monkeypatch, TREV_1_0_MODEL_ID)
    chain = NAMED_DECISION_MODEL_PROVIDERS[TREV_1_0_MODEL_ID]
    prices = (4_000_000, 2_000_000, 3_000_000, 1_000_000)
    for host, price in zip(chain, prices, strict=True):
        route = catalog.MODEL_ENDPOINTS[f"{backing}@{host}/prepaid"]
        monkeypatch.setitem(
            catalog.MODEL_ENDPOINTS, route.id,
            replace(route, prompt_price_microdollars_per_million_tokens=price),
        )
    live = dict(catalog_registry.MODEL_ENDPOINTS)

    def without(*providers: str) -> dict[str, Any]:
        return {
            key: endpoint
            for key, endpoint in live.items()
            if not (endpoint.model_id == backing and endpoint.provider in providers)
        }

    def chain_prices(endpoints: dict[str, Any]) -> list[int]:
        return [
            e.prompt_price_microdollars_per_million_tokens
            for e in endpoints.values()
            if e.model_id == backing and e.provider in chain and not e.is_byok
        ]

    # The preferred host is gone: still priced, from the hosts that remain.
    monkeypatch.setattr(catalog_registry, "MODEL_ENDPOINTS", without(chain[0]))
    degraded = catalog_registry._named_decision_model_with_chain_prices(TREV_1_0_MODEL_ID)
    remaining = chain_prices(without(chain[0]))
    assert remaining, "fixture: the chain needs more than one host for this to mean anything"
    assert degraded.prompt_price_microdollars_per_million_tokens == max(remaining)

    # Every chain host is gone: no price to read, and still no exception.
    monkeypatch.setattr(catalog_registry, "MODEL_ENDPOINTS", without(*chain))
    unroutable = catalog_registry._named_decision_model_with_chain_prices(TREV_1_0_MODEL_ID)
    assert unroutable == MODELS[TREV_1_0_MODEL_ID]


@pytest.mark.provider_health
@pytest.mark.parametrize("model_id", NAMED_IDS)
def test_the_preferred_unretired_host_still_serves_the_backing_model(model_id: str) -> None:
    # The name sells this host's measured speed. If this fails, a provider
    # delisted the model: re-measure before changing the chain. Production is
    # already serving from the rest of the chain (or answering 503 for this one
    # name, or not offering it without its backing model), which is why this is
    # a provider_health check and not a RuntimeError at import or a release gate.
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    # A host whose reviewed retirement of the backing model has taken effect
    # has left the chain on the record; the first host after it is preferred.
    active = _expected_active_chain(model_id)
    if _every_host_is_held(model_id):
        assert not _serving_chain(model_id)
        return
    assert active, f"{model_id} has no unretired host left on its chain"
    preferred = active[0]
    assert preferred in {
        endpoint.provider for endpoint in endpoints_for_model(backing) if not endpoint.is_byok
    }, f"{preferred} no longer serves {backing}, the model behind {model_id}"


def test_a_decision_model_is_not_a_base_for_a_custom_chat_model() -> None:
    from trusted_router.custom_model_rules import (
        is_allowed_custom_model_base,
        require_custom_model_base_model,
    )

    for model_id in (JEV, *PRESENT_NAMED_IDS):
        assert not is_allowed_custom_model_base(MODELS[model_id]), model_id
        with pytest.raises(Exception) as raised:  # noqa: PT011 - api_error is an HTTPException
            require_custom_model_base_model(model_id)
        assert getattr(raised.value, "status_code", None) == 400
    # The chat models the gateway happens to drive as decision functions are
    # ordinary chat models and stay valid bases.
    ordinary = [model_id for model_id in PRESENT_NATIVE_IDS if model_id not in NAMED_IDS]
    assert ordinary, "fixture: the chat models behind the names should still be listed"
    for model_id in ordinary:
        assert is_allowed_custom_model_base(MODELS[model_id]), model_id


@pytest.mark.live_catalog
@pytest.mark.parametrize("model_id", OFFERED_NAMED_IDS)
def test_a_named_model_is_advertised_as_available_exactly_when_authorize_can_serve_it(
    model_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named decision model has no endpoints of its own, so GET /v1/models read
    an empty list and said `prepaid_available: false` while authorize served it
    on Credits. A client filtering the catalog on that flag never saw trev."""
    from trusted_router import catalog, catalog_registry

    shape = model_to_openrouter_shape(MODELS[model_id])["trustedrouter"]
    assert shape["prepaid_available"] is True  # type: ignore[index]
    assert shape["byok_available"] is False  # type: ignore[index]

    # ...and it is not a constant: with no chain host left, authorize answers
    # 503 and the catalog must stop advertising it.
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    chain = NAMED_DECISION_MODEL_PROVIDERS[model_id]
    without_chain = {
        key: endpoint
        for key, endpoint in catalog_registry.MODEL_ENDPOINTS.items()
        if not (endpoint.model_id == backing and endpoint.provider in chain)
    }
    monkeypatch.setattr(catalog, "MODEL_ENDPOINTS", without_chain)
    dark = model_to_openrouter_shape(MODELS[model_id])["trustedrouter"]
    assert dark["prepaid_available"] is False  # type: ignore[index]


@pytest.mark.parametrize("model_id", NAMED_IDS)
def test_the_control_plane_starts_without_a_named_models_backing_model(model_id: str) -> None:
    """The catalog is rebuilt at import from data an hourly job refreshes. If the
    backing model left it ALTOGETHER, `MODELS[backing]` in the trev clone raised
    KeyError and nothing started. The earlier delisting test removed endpoints
    AFTER a successful import, so it could not see this. A fresh interpreter is
    the only honest way to test import, and the only one that does not poison
    the modules the rest of the suite shares."""
    import os
    import subprocess
    import sys
    import textwrap

    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    # When a host has already dropped the backing model, today's catalog is the
    # state under test and there is nothing left to remove.
    expect_removal = backing in MODELS
    program = textwrap.dedent(
        f"""
        from trusted_router import catalog_ingest

        BACKING = {backing!r}
        EXPECT_REMOVAL = {expect_removal!r}

        removed_from = []

        def without_backing(source, build):
            def filtered(**kwargs):
                models, endpoints = build(**kwargs)
                if BACKING in models:
                    removed_from.append(source)
                return (
                    {{k: v for k, v in models.items() if k != BACKING}},
                    {{k: v for k, v in endpoints.items() if v.model_id != BACKING}},
                )
            return filtered

        # A backing model can come from the shared snapshot or from a provider's
        # own manifest; it has to be gone from both.
        catalog_ingest._ingested_models_and_endpoints = without_backing(
            "snapshot", catalog_ingest._ingested_models_and_endpoints
        )
        catalog_ingest._supplemental_provider_models_and_endpoints = without_backing(
            "supplemental", catalog_ingest._supplemental_provider_models_and_endpoints
        )

        from trusted_router.catalog import MODELS, model_to_openrouter_shape  # the import under test
        assert bool(removed_from) == EXPECT_REMOVAL, "fixture: the backing model's sources changed"
        assert BACKING not in MODELS, "fixture: the backing model is still in the catalog"
        assert {model_id!r} not in MODELS, "a name is offered without a model behind it"
        assert "typesafe-ai/jev" in MODELS and len(MODELS) > 500
        print("STARTED", len(MODELS))
        """
    )
    result = subprocess.run(  # noqa: S603 - fixed argv: this interpreter, a literal program
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "PYTHONPATH": "src"},
        check=False,
    )
    assert result.returncode == 0, result.stderr[-1500:]
    assert "STARTED" in result.stdout


def test_a_named_model_is_offered_only_where_it_can_be_used(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chat picker and the custom-model base list read the public shape. A
    name kept `supports_chat` there (it needs it internally, so authorize can
    route its chat model) and was offered in both, which then refused it."""
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    picker = {row["id"]: row for row in client.get("/v1/models/picker").json()["data"]}
    # A name whose hosts are all gone or held is not offered at all.
    assert not (set(PRESENT_NAMED_IDS) - set(OFFERED_NAMED_IDS)) & set(picker)
    for model_id in OFFERED_NAMED_IDS:
        assert picker[model_id]["trustedrouter"]["supports_chat"] is False, model_id
        shape = model_to_openrouter_shape(MODELS[model_id])
        # ...and it lists what /v1/decide takes, not the chat model's parameters.
        assert shape["supported_parameters"] == ["max_tokens", "reasoning"], model_id
    assert picker["openai/gpt-oss-20b"]["trustedrouter"]["supports_chat"] is True


@pytest.mark.live_catalog
def test_a_named_model_is_never_drawn_as_a_chat_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The meta-routers (auto, cheap, monitor...) draw from pools of regular chat
    models. A name is a chat model INTERNALLY, and the cheapest one (mev) took its
    provider's slot in the cheap pool -- out of sight only while the pool was cut
    at eight. Drawn, it would have been authorized on a chat route and refused."""
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    from trusted_router import routing_candidates

    everything = len(MODELS)
    pool = {model.id for model in routing_candidates.cheap_candidate_models(limit=everything)}
    assert pool, "control: the cheap pool is not empty"
    assert "openai/gpt-oss-20b" in {
        model.id for model in MODELS.values() if routing_candidates._is_regular_chat_model(model)
    }, "control: a plain chat model still counts"
    for model_id in PRESENT_NAMED_IDS:
        assert not routing_candidates._is_regular_chat_model(MODELS[model_id]), model_id
        assert model_id not in pool, model_id


@pytest.mark.parametrize("model_id", PRESENT_NAMED_IDS)
def test_a_named_model_reads_as_a_decision_model_everywhere_it_is_shown(
    model_id: str, client: Any
) -> None:
    shape: dict[str, Any] = model_to_openrouter_shape(MODELS[model_id])
    assert shape["architecture"]["modality"] == "text->decision"
    page = client.get(f"/models/{model_id}")
    assert page.status_code == 200, page.text[:200]
    assert "<dt>Modes</dt><dd>decide</dd>" in page.text
    assert "chat.completions.create" not in page.text


@pytest.mark.parametrize("model_id", [*PRESENT_NAMED_IDS, "typesafe-ai/jev"])
def test_a_decision_models_api_page_shows_the_decide_call(
    model_id: str, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/models/<id>/api ended in `client.chat.completions.create(model=<id>)` for
    every model in the catalog, decision models included."""
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    page = client.get(f"/models/{model_id}/api")
    assert page.status_code == 200, page.text[:200]
    assert "chat.completions.create" not in page.text
    assert "/decide" in page.text
    assert f'"model": "{model_id}"' in page.text
    # Control: a chat model's page is unchanged, tuned for /v1/decide or not.
    chat = client.get("/models/openai/gpt-oss-20b/api")
    assert chat.status_code == 200, chat.text[:200]
    assert "chat.completions.create" in chat.text


def _serve_the_compared_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """mev, trev and oev with their chat models (Mercury 2, gpt-oss-120b and
    gpt-oss-20b), on fixture routes: a comparison page needs both models in the
    catalog, and a provider delisting the one host behind a name drops the name."""
    bypass_catalog_caches(monkeypatch)
    for model_id in (MEV_1_0_MODEL_ID, TREV_1_0_MODEL_ID, OEV_1_0_MODEL_ID):
        _serve_on_fixture_routes(monkeypatch, model_id)


def test_a_comparison_page_shows_a_call_the_model_accepts(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison page ended with `client.chat.completions.create(model=<left>)`
    whatever the left model was: for a decision model, a call that is refused."""
    _serve_the_compared_names(monkeypatch)
    page = client.get("/compare/models/trustedrouter/mev-1.0/vs/trustedrouter/trev-1.0")
    assert page.status_code == 200, page.text[:200]
    assert "chat.completions.create" not in page.text
    assert "/decide" in page.text
    assert '"model": "trustedrouter/mev-1.0"' in page.text
    # Control: a chat model still gets the chat example, and a tuned chat model
    # is labelled for both routes.
    chat = client.get("/compare/models/openai/gpt-oss-20b/vs/openai/gpt-oss-120b")
    assert chat.status_code == 200, chat.text[:200]
    assert "chat.completions.create" in chat.text
    assert '<span class="pill">chat</span>' in chat.text
    assert '<span class="pill">decide</span>' in chat.text


def test_a_comparison_faq_names_a_call_both_models_accept(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its last answer was "change only the model id" for EVERY pair, which is a
    400 when one is a decision model and the call is chat. Two fixes then denied a
    call some pair DOES share. It now claims only what the flags prove (both chat;
    both take decisions -- authorize drives any chat model on /v1/decide) and
    otherwise promises nothing either way."""
    _serve_the_compared_names(monkeypatch)
    # The catalog's only chat model that also makes images is Google's, so the
    # pair gets fixture models of each kind.
    chat_and_image = serve_on_fixture_route(
        monkeypatch, "fixture/chat-and-image", "google-ai-studio", author="google-ai-studio",
        model=Model(id="fixture/chat-and-image", name="Fixture Chat And Image",
                    provider="google-ai-studio",
                    context_length=131_072, input_modalities=("text", "image"),
                    output_modalities=("text", "image")),
    ).model_id
    image_only = serve_on_fixture_route(
        monkeypatch, "fixture/image-only", "recraft", author="recraft",
        model=Model(id="fixture/image-only", name="Fixture Image Only", provider="recraft",
                    context_length=4_096, supports_chat=False, output_modalities=("image",)),
    ).model_id
    mixed = client.get("/compare/models/openai/gpt-oss-20b/vs/trustedrouter/oev-1.0").text
    assert f"Both take the same request on POST {DECIDE_PATH}" in mixed
    assert "TrustedRouter Oev 1.0 does not take chat requests." in mixed
    assert "OpenAI-compatible TrustedRouter base URL and API key" not in mixed  # the chat answer
    both_decide = client.get("/compare/models/trustedrouter/mev-1.0/vs/trustedrouter/trev-1.0").text
    assert f"Both take the same request on POST {DECIDE_PATH}" in both_decide
    assert "does not take chat requests" not in both_decide
    both_chat = client.get("/compare/models/openai/gpt-oss-20b/vs/openai/gpt-oss-120b").text
    assert "OpenAI-compatible TrustedRouter base URL and API key" in both_chat
    # Anything else gets no promise in either direction: not "swap the id" (an
    # embedding model beside a decision model), and not "they share no call" (a
    # chat model that also generates images, beside an image model, shares one).
    embedding = next(m.id for m in MODELS.values() if m.supports_embeddings and not m.supports_chat)
    for path in (
        f"/compare/models/{embedding}/vs/trustedrouter/trev-1.0",
        f"/compare/models/{chat_and_image}/vs/{image_only}",
    ):
        page = client.get(path)
        assert page.status_code == 200, (path, page.text[:200])
        assert "At least one of them is not a chat model" in page.text, path
        assert "change only the model id" not in page.text, path
        assert "not with the same call" not in page.text, path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_id",
    # A vehicle chat model is always cataloged (tests/catalog_vehicles.py); the
    # private proxy only while Mistral Large, its backing model, is.
    [
        "anthropic/claude-haiku-4.5",
        *(["trustedrouter/archimedes-1.0"] if "trustedrouter/archimedes-1.0" in MODELS else []),
    ],
)
async def test_any_chat_model_is_accepted_on_the_decide_route(model_id: str) -> None:
    # What the comparison FAQ's "both take /v1/decide" rests on.
    response = await _authorize(
        {
            "model": model_id,
            "route_type": "decide",
            "estimated_input_tokens": 300,
            "max_output_tokens": 300,
        }
    )
    assert response.status_code == 200, response.text


def test_a_deep_link_cannot_put_a_non_chat_model_in_a_chat() -> None:
    """/chat?model=<id> selects the model before the catalog is loaded and never
    looked again, so the picker's filter did not apply to it. (Behavior checked
    in a browser; this pins the pieces, in this repo's idiom for static scripts.)"""
    js = Path("src/trusted_router/static/chat.js").read_text()
    load = js[js.index("async function loadModels()") :]
    load = load[: load.index("function dropModelsThatCannotChat()")]
    assert "dropModelsThatCannotChat();" in load, "revalidate once the catalog is known"
    drop = js[js.index("function dropModelsThatCannotChat()") :]
    drop = drop[: drop.index("function normalizeModel(raw)")]
    assert "row.supports_chat !== false" in drop
    # NOT DEFAULT_MODEL_ID: with a deep link, that is the model being refused.
    assert "slot.model_id = FALLBACK_CHAT_MODEL_ID;" in drop
    assert "DEFAULT_MODEL_ID" not in drop
    assert 'const FALLBACK_CHAT_MODEL_ID = "trustedrouter/plato";' in js
    assert "URL_MODEL_CANNOT_CHAT ? FALLBACK_CHAT_MODEL_ID : DEFAULT_MODEL_ID" in js


def test_the_playgrounds_offer_only_chat_models() -> None:
    """/chat and /synth call chat completions and nothing else, and they read
    the picker projection. Both dropped `internal_only` rows and kept the rest,
    so every embedding, image, video and decision model was selectable and then
    refused. (Source assertions are this repo's idiom for its static scripts.)"""
    static = Path("src/trusted_router/static")
    for script in ("chat.js", "fusion.js"):
        source = (static / script).read_text()
        picker = source[source.index("function renderModelPicker()") :]
        picker = picker[: picker.index("PICKER_FILTERS.vision")]
        assert "supports_chat === false) return false" in picker, script
    # chat.js normalizes rows itself when the shared catalog script is absent. A
    # row without the flag reads `undefined`, which the filter lets through.
    chat = (static / "chat.js").read_text()
    fallback = chat[chat.index("function normalizeModel(raw)") :]
    fallback = fallback[: fallback.index("Heuristic capability detection")]
    assert "supports_chat: ext.supports_chat !== false" in fallback
    shared = (static / "model_catalog.js").read_text()
    assert "supports_chat: ext.supports_chat !== false" in shared
