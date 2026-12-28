from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.test_settle_post_reply import (
    one_commit_scenario as one_commit_scenario,
)
from tests.test_settle_post_reply import (
    scenario as scenario,
)
from trusted_router.catalog import (
    ARCHIMEDES_1_0_BACKING_MODEL_ID,
    ARCHIMEDES_1_0_MODEL_ID,
    MODEL_ENDPOINTS,
    MODELS,
    default_endpoint_for_model,
    endpoint_for_id,
    endpoints_for_model,
)
from trusted_router.catalog_data import Model
from trusted_router.catalog_registry import archimedes_model
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import token_cost_microdollars
from trusted_router.partner_billing import (
    PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX,
    PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX,
    PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
    PARTNER_OPERATOR_COST_SETTLE_FIELD,
)
from trusted_router.routes.helpers import cost_microdollars
from trusted_router.routes.internal import gateway as gateway_routes
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.storage import STORE, CreditAccount, Workspace, configure_store
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_codec import json_body
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_models import ProviderBenchmarkSample


def _client_and_key() -> tuple[TestClient, dict]:
    app = create_app(Settings(environment="test"), init_observability=False)
    client = TestClient(app)
    created = client.post(
        "/v1/keys",
        headers={"x-trustedrouter-user": "alice@example.com"},
        json={"name": "gateway fallback", "include_byok_in_limit": True},
    )
    assert created.status_code == 201, created.text
    return client, created.json()["data"]


def _serve_archimedes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Archimedes over Mistral Large 4 on one fixture Credits route. Mistral
    delisting Mistral Large 4 takes Archimedes out of the catalog with it, and
    the private-proxy rule holds whatever Mistral lists today."""
    drop_routes(monkeypatch, ARCHIMEDES_1_0_BACKING_MODEL_ID)
    serve_on_fixture_route(
        monkeypatch, ARCHIMEDES_1_0_BACKING_MODEL_ID, "mistral", author="mistral",
        model=Model(
            id=ARCHIMEDES_1_0_BACKING_MODEL_ID, name="Mistral Large 4", provider="mistral",
            context_length=262_144, prepaid_available=True,
        ),
    )
    if ARCHIMEDES_1_0_MODEL_ID not in MODELS:
        monkeypatch.setitem(
            MODELS, ARCHIMEDES_1_0_MODEL_ID, archimedes_model(MODELS[ARCHIMEDES_1_0_BACKING_MODEL_ID])
        )


def test_gateway_archimedes_authorizes_private_credits_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_archimedes(monkeypatch)
    client, key = _client_and_key()

    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": ARCHIMEDES_1_0_MODEL_ID,
            "estimated_input_tokens": 11,
            "max_output_tokens": 3,
            "idempotency_key": "archimedes-private-proxy",
        },
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["requested_model"] == ARCHIMEDES_1_0_MODEL_ID
    assert data["response_model"] == ARCHIMEDES_1_0_MODEL_ID
    assert data["hide_public_metadata"] is True
    assert data["model"] == ARCHIMEDES_1_0_BACKING_MODEL_ID
    assert data["usage_type"] == "Credits"
    assert {candidate["model"] for candidate in data["route_candidates"]} == {
        ARCHIMEDES_1_0_BACKING_MODEL_ID
    }
    assert {candidate["usage_type"] for candidate in data["route_candidates"]} == {"Credits"}

    direct = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": ARCHIMEDES_1_0_BACKING_MODEL_ID,
            "estimated_input_tokens": 11,
            "max_output_tokens": 3,
            "idempotency_key": "mistral-large-direct-price-comparison",
            "provider": {"usage": "credits"},
        },
    )
    assert direct.status_code == 200, direct.text
    assert data["estimated_cost_microdollars"] == direct.json()["data"][
        "estimated_cost_microdollars"
    ]


def test_gateway_archimedes_rejects_byok_and_fallback_arrays() -> None:
    client, key = _client_and_key()

    byok = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": ARCHIMEDES_1_0_MODEL_ID,
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
            "idempotency_key": "archimedes-byok",
            "provider": {"usage": "byok"},
        },
    )
    assert byok.status_code == 400, byok.text

    fallbacks = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": ARCHIMEDES_1_0_MODEL_ID,
            "models": ["openai/gpt-5.4-nano"],
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
            "idempotency_key": "archimedes-fallback-array",
        },
    )
    assert fallbacks.status_code == 400, fallbacks.text
    assert (
        fallbacks.json()["error"]["message"]
        == "Private proxy models cannot be combined with models fallback arrays"
    )


def test_gateway_authorize_never_escapes_no_fallback_provider_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "google/gemma-4-31b-it", "tinfoil", author="google-ai-studio",
        upstream_id="gemma4-31b",
    )
    client, key = _client_and_key()

    unavailable = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "google/gemma-4-31b-it",
            "estimated_input_tokens": 4,
            "max_output_tokens": 2,
            "idempotency_key": "provider-order-unavailable",
            "provider": {
                "order": ["moonshot"],
                "allow_fallbacks": False,
            },
        },
    )

    assert unavailable.status_code == 400, unavailable.text
    assert "provider filters" in unavailable.json()["error"]["message"].lower()

    pinned = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "google/gemma-4-31b-it",
            "estimated_input_tokens": 4,
            "max_output_tokens": 2,
            "idempotency_key": "provider-order-tinfoil",
            "provider": {
                "order": ["tinfoil"],
                "allow_fallbacks": False,
            },
        },
    )

    assert pinned.status_code == 200, pinned.text
    data = pinned.json()["data"]
    assert data["provider"] == "tinfoil"
    assert {candidate["provider"] for candidate in data["route_candidates"]} == {
        "tinfoil"
    }


def test_gateway_authorize_fake_spanner_uses_typed_without_allowlist_settings() -> None:
    store, db = make_fake_store()
    ws = "ws_gcp_capability_authorize"
    store._write_entity("workspace", ws, Workspace(id=ws, name="GCP", owner_user_id="u"))
    store._write_entity(
        "credit",
        ws,
        CreditAccount(workspace_id=ws),
    )
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(ws, 0)] = {
        "workspace_id": ws,
        "shard": 0,
        "total_credits": 10_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, api_key = store.create_api_key(
        workspace_id=ws,
        name="gateway typed",
        creator_user_id="u",
    )
    configure_store(store)
    settings = Settings(environment="test")
    client = TestClient(create_app(settings, configure_store_arg=False, init_observability=False))

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": api_key.hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 1_000,
        },
    )

    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["credit_reservation_id"] in db.reservations
    assert ("reservation", data["credit_reservation_id"]) not in db.rows


def test_sakana_fugu_uses_exact_global_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "sakana-ai/fugu-ultra-v1.1", "sakana", author="sakana",
        context_length=1_000_000, upstream_id="fugu-ultra-v1.1",
        prompt_price_microdollars_per_million_tokens=5_000_000,
        completion_price_microdollars_per_million_tokens=30_000_000,
    )
    store, _db = make_fake_store(request_record_write_mode="typed")
    workspace = store.create_workspace(
        "owner",
        "sakana-fugu-global-settlement",
        trial_credit_microdollars=100_000_000,
    )
    _raw, api_key = store.create_api_key(
        workspace_id=workspace.id,
        name="sakana-fugu",
        creator_user_id="owner",
    )
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": api_key.hash,
            "model": "sakana-ai/fugu-ultra-v1.1",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 100,
            "route_type": "chat.completions",
            "idempotency_key": "sakana-fugu-global-settlement",
        },
    )

    assert response.status_code == 200, response.text
    authorization = store.get_gateway_authorization(response.json()["data"]["authorization_id"])
    assert authorization is not None
    assert authorization.provider == "sakana"
    assert authorization.settlement == "local"


def test_sakana_fugu_fails_closed_from_unsupported_europe_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "sakana-ai/fugu-ultra-v1.1", "sakana", author="sakana",
        context_length=1_000_000, upstream_id="fugu-ultra-v1.1",
        prompt_price_microdollars_per_million_tokens=5_000_000,
        completion_price_microdollars_per_million_tokens=30_000_000,
    )
    store, _db = make_fake_store(request_record_write_mode="typed")
    workspace = store.create_workspace(
        "owner",
        "sakana-fugu-europe",
        trial_credit_microdollars=100_000_000,
    )
    _raw, api_key = store.create_api_key(
        workspace_id=workspace.id,
        name="sakana-fugu-europe",
        creator_user_id="owner",
    )
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": api_key.hash,
            "model": "sakana-ai/fugu-ultra-v1.1",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 100,
            "region": "europe-west4",
            "route_type": "chat.completions",
            "idempotency_key": "sakana-fugu-europe",
        },
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "provider_not_supported"


def test_uncapped_key_authorizes_on_exact_global_path() -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = store.create_workspace(
        "owner",
        "uncapped-exact-global",
        trial_credit_microdollars=100_000_000,
    )
    _raw, api_key = store.create_api_key(
        workspace_id=workspace.id,
        name="uncapped",
        creator_user_id="owner",
    )
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": api_key.hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 100,
            "route_type": "chat.completions",
            "idempotency_key": "uncapped-exact-global",
        },
    )

    assert response.status_code == 200, response.text
    authorization = store.get_gateway_authorization(response.json()["data"]["authorization_id"])
    assert authorization is not None
    assert authorization.settlement == "local"
    reservation = db.reservations[str(authorization.credit_reservation_id)]
    assert reservation["credit_reserved_micro"] == authorization.estimated_microdollars
    assert reservation["credit_reserved_micro"] > 0


def test_capped_key_stays_on_exact_global_authorization_path() -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = store.create_workspace(
        "owner",
        "capped-exact-global",
        trial_credit_microdollars=100_000_000,
    )
    _raw, api_key = store.create_api_key(
        workspace_id=workspace.id,
        name="capped",
        creator_user_id="owner",
        limit_microdollars=1_000_000,
    )
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": api_key.hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 100,
            "route_type": "chat.completions",
            "idempotency_key": "capped-exact-global",
        },
    )

    assert response.status_code == 200, response.text
    authorization = store.get_gateway_authorization(response.json()["data"]["authorization_id"])
    assert authorization is not None
    assert authorization.settlement == "local"
    reservation = db.reservations[str(authorization.credit_reservation_id)]
    assert reservation["credit_reserved_micro"] == authorization.estimated_microdollars
    assert reservation["credit_reserved_micro"] > 0


def test_gateway_web_search_cost_uses_typed_reservation_and_finalize() -> None:
    store, db = make_fake_store()
    ws = "ws_gcp_web_search_cost"
    store._write_entity("workspace", ws, Workspace(id=ws, name="GCP", owner_user_id="u"))
    store._write_entity("credit", ws, CreditAccount(workspace_id=ws))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(ws, 0)] = {
        "workspace_id": ws,
        "shard": 0,
        "total_credits": 10_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, api_key = store.create_api_key(
        workspace_id=ws,
        name="typed web search",
        creator_user_id="u",
    )
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": api_key.hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 4,
            "route_type": "responses.web_search.planner",
            "additional_cost_reservation_microdollars": 300_000,
            "idempotency_key": "typed-web-search",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    authorization = store.get_gateway_authorization(auth_data["authorization_id"])
    assert authorization is not None
    assert authorization.additional_cost_reservation_microdollars == 300_000
    reservation = db.reservations[auth_data["credit_reservation_id"]]
    assert reservation["credit_reserved_micro"] == authorization.estimated_microdollars

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "route_type": "responses.web_search.planner",
            "additional_cost_microdollars": 7_000,
            "elapsed_seconds": 0.2,
        },
    )
    assert settle.status_code == 200, settle.text
    settled_cost = settle.json()["data"]["cost_microdollars"]
    balance = db.typed[CREDIT_BALANCE_TABLE][(ws, 0)]
    assert balance["reserved"] == 0
    assert balance["total_usage"] == settled_cost
    assert settled_cost >= 7_000


@pytest.mark.parametrize("region", [None, "us-central1", "eu-west-1"])
def test_gateway_authorizes_every_liberty_alias_to_working_nemotron_hosts(
    monkeypatch: pytest.MonkeyPatch, region: str | None,
) -> None:
    # Every liberty alias offers each Credits host the catalog serves Nemotron
    # on, whichever those are today; Fireworks serves it here on a fixture route
    # (Baseten retires it on 2026-12-24).
    nemotron = "nvidia/nemotron-3-ultra-550b-a55b"
    serve_on_fixture_route(
        monkeypatch, nemotron, "fireworks", author="nvidia", context_length=262_144,
        upstream_id="accounts/fireworks/models/nemotron-3-ultra-nvfp4",
    )
    client, key = _client_and_key()

    for model_id in (
        "trustedrouter/liberty-1.0",
        "trustedrouter/liberty-1.0-1m",
        "trustedrouter/liberty-2.0",
        "trustedrouter/liberty-3.0",
    ):
        authorize = client.post(
            "/v1/internal/gateway/authorize",
            json={
                "api_key_hash": key["hash"],
                "model": model_id,
                "estimated_input_tokens": 1,
                "max_output_tokens": 1,
                **({"region": region} if region else {}),
            },
        )

        assert authorize.status_code == 200, (model_id, authorize.text)
        routes = authorize.json()["data"]["route_candidates"]
        assert routes, model_id
        nemotron_hosts = {
            route["provider"]
            for route in routes
            if route["model"] == nemotron and route["usage_type"] == "Credits"
        }
        expected_hosts = {
            endpoint.provider
            for endpoint in endpoints_for_model(nemotron)
            if endpoint.usage_type == "Credits"
        }
        assert "fireworks" in expected_hosts
        # Doubleword is compiled into GCP only, and W&B's managed key is on
        # the GCP gateways only. An omitted region is not evidence of a GCP
        # gateway, even through a Liberty alias.
        if region != "us-central1":
            for gcp_only in ("doubleword", "wandb"):
                expected_hosts.discard(gcp_only)
                assert gcp_only not in nemotron_hosts, (model_id, region)
        assert expected_hosts <= nemotron_hosts, (model_id, routes)
        assert "gmi" not in nemotron_hosts, (model_id, routes)


def _serve_nemotron_for_parasail_liberty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parasail Liberty 2.0 routes through Nemotron 3 Ultra, here on one
    fixture Credits route whichever hosts list the model today: its billing
    contract holds whatever serves it. Whether Liberty may run without
    Nemotron is a product question, not a billing one."""
    nemotron = "nvidia/nemotron-3-ultra-550b-a55b"
    drop_routes(monkeypatch, nemotron)
    serve_on_fixture_route(
        monkeypatch, nemotron, "fireworks", author="nvidia", context_length=262_144,
        upstream_id="accounts/fireworks/models/nemotron-3-ultra-nvfp4",
    )


def test_parasail_liberty_uses_fixed_top_level_price_and_public_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_nemotron_for_parasail_liberty(monkeypatch)
    client, key = _client_and_key()

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "parasail/liberty-2.0",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 100,
            "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
            "idempotency_key": "req-parasail-liberty-top",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["estimated_cost_microdollars"] == 3_900
    assert auth_data["requested_model"] == "parasail/liberty-2.0"
    assert auth_data["usage_type"] == "Credits"
    assert auth_data["route_candidates"]
    assert all(route["usage_type"] == "Credits" for route in auth_data["route_candidates"])

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 1_234,
            "actual_output_tokens": 567,
            "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
            "request_id": "req-parasail-liberty-top",
            "elapsed_seconds": 1.0,
        },
    )
    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    assert data["cost_microdollars"] == 13_241
    assert data["model"] == "parasail/liberty-2.0"
    assert data["provider"] == "parasail"

    generation = STORE.get_generation(data["generation_id"])
    assert generation is not None
    assert generation.model == "parasail/liberty-2.0"
    assert generation.provider == "parasail"
    assert generation.total_cost_microdollars == 13_241


def test_parasail_liberty_minimum_is_reserved_and_settled_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_nemotron_for_parasail_liberty(monkeypatch)
    client, key = _client_and_key()
    money = STORE.credit_money[key["workspace_id"]]
    usage_before = money.total_usage_microdollars

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "parasail/liberty-2.0",
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
            "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
            "idempotency_key": "req-parasail-liberty-minimum",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["estimated_cost_microdollars"] == 1_000
    assert auth_data["candidate_cost_reporting"] is False
    for candidate in auth_data["route_candidates"]:
        endpoint = MODEL_ENDPOINTS[candidate["endpoint_id"]]
        monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, replace(
            endpoint, prompt_price_microdollars_per_million_tokens=9_000_000,
        ))

    settle_body = {
        "authorization_id": auth_data["authorization_id"],
        "actual_input_tokens": 8,
        "actual_output_tokens": 3,
        "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
        "request_id": "req-parasail-liberty-minimum",
        "elapsed_seconds": 0.1,
    }
    settle = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == 1_000
    assert money.total_usage_microdollars == usage_before + 1_000

    replay = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    assert money.total_usage_microdollars == usage_before + 1_000


def test_parasail_liberty_failed_request_refunds_minimum_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_nemotron_for_parasail_liberty(monkeypatch)
    client, key = _client_and_key()
    money = STORE.credit_money[key["workspace_id"]]
    usage_before = money.total_usage_microdollars

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "parasail/liberty-2.0",
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
            "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
            "idempotency_key": "req-parasail-liberty-minimum-refund",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["estimated_cost_microdollars"] == 1_000

    refund = client.post(
        "/v1/internal/gateway/refund",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 1,
            "actual_output_tokens": 0,
            "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
            "request_id": "req-parasail-liberty-minimum-refund",
            "elapsed_seconds": 0.1,
            "error_status": 503,
            "error_type": "provider_error",
        },
    )
    assert refund.status_code == 200, refund.text
    assert money.total_usage_microdollars == usage_before
    assert money.reserved_microdollars == 0
    assert not STORE.generation_store.generations


def test_perplexity_fixed_request_fee_settles_once_and_refunds_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "perplexity/sonar", "perplexity", author="perplexity",
        upstream_id="sonar", request_price_microdollars=5_275,
        prompt_price_microdollars_per_million_tokens=263_750,
        completion_price_microdollars_per_million_tokens=2_637_500,
    )
    client, key = _client_and_key()
    money = STORE.credit_money[key["workspace_id"]]
    endpoint = endpoint_for_id("perplexity/sonar@perplexity/prepaid")
    assert endpoint is not None
    usage_before = money.total_usage_microdollars

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "perplexity/sonar",
            "estimated_input_tokens": 4,
            "max_output_tokens": 2,
            "route_type": "chat.completions",
            "idempotency_key": "req-perplexity-fixed-settle",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    expected = gateway_routes._endpoint_cost_microdollars(endpoint, 4, 2)
    assert auth_data["estimated_cost_microdollars"] == expected

    settle_body = {
        "authorization_id": auth_data["authorization_id"],
        "actual_input_tokens": 4,
        "actual_output_tokens": 2,
        "route_type": "chat.completions",
        "request_id": "req-perplexity-fixed-settle",
        "elapsed_seconds": 0.2,
    }
    settle = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    assert money.total_usage_microdollars == usage_before + expected

    replay = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    assert money.total_usage_microdollars == usage_before + expected

    failed = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "perplexity/sonar",
            "estimated_input_tokens": 4,
            "max_output_tokens": 2,
            "route_type": "chat.completions",
            "idempotency_key": "req-perplexity-fixed-refund",
        },
    )
    assert failed.status_code == 200, failed.text
    failed_data = failed.json()["data"]
    assert failed_data["estimated_cost_microdollars"] == expected

    refund = client.post(
        "/v1/internal/gateway/refund",
        json={
            "authorization_id": failed_data["authorization_id"],
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "route_type": "chat.completions",
            "request_id": "req-perplexity-fixed-refund",
            "elapsed_seconds": 0.1,
            "error_status": 503,
            "error_type": "provider_error",
        },
    )
    assert refund.status_code == 200, refund.text
    assert money.total_usage_microdollars == usage_before + expected
    assert money.reserved_microdollars == 0


def test_parasail_liberty_internal_calls_are_customer_cost_zero(
    monkeypatch,
) -> None:
    _serve_nemotron_for_parasail_liberty(monkeypatch)
    client, key = _client_and_key()
    route_type = f"{PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX}advisor.worker"
    auto_refills: list[str] = []
    successful_calls: list[str] = []
    monkeypatch.setattr(
        gateway_routes,
        "_schedule_auto_refill",
        lambda workspace_id, *_args, **_kwargs: auto_refills.append(workspace_id),
    )
    monkeypatch.setattr(
        gateway_routes,
        "record_successful_api_call_safely",
        lambda workspace_id, **_kwargs: successful_calls.append(workspace_id),
    )

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
            "estimated_input_tokens": 10_000,
            "max_output_tokens": 2_000,
            "route_type": route_type,
            "idempotency_key": (f"{PARASAIL_LIBERTY_2_0_IDEMPOTENCY_PREFIX}req:worker:0"),
            "provider": {
                "order": ["parasail"],
                "allow_fallbacks": True,
                "sort": "throughput",
            },
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["estimated_cost_microdollars"] == 0
    assert auth_data["route_candidates"]
    assert all(route["provider"] != "parasail" for route in auth_data["route_candidates"])
    assert all(route["usage_type"] == "Credits" for route in auth_data["route_candidates"])

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 9_000,
            "actual_output_tokens": 1_500,
            "route_type": route_type,
            "request_id": "req-parasail-liberty-worker",
            "elapsed_seconds": 1.0,
            PARTNER_OPERATOR_COST_SETTLE_FIELD: 999_999_999,
        },
    )
    assert settle.status_code == 200, settle.text
    settle_data = settle.json()["data"]
    assert settle_data["cost_microdollars"] == 0
    generation = STORE.get_generation(settle_data["generation_id"])
    assert generation is not None
    selected_endpoint = endpoint_for_id(settle_data["endpoint_id"])
    assert selected_endpoint is not None
    authorization = STORE.get_gateway_authorization(auth_data["authorization_id"])
    assert authorization is not None
    assert generation.operator_cost_microdollars == gateway_routes._endpoint_cost_microdollars(
        selected_endpoint,
        9_000,
        1_500,
        effective_at=authorization.created_at,
    )
    assert "operator_cost_microdollars" not in generation.to_openrouter_generation()
    activity = STORE.activity_events(key["workspace_id"])
    internal_activity = next(row for row in activity if row["id"] == generation.id)
    assert "operator_cost_microdollars" not in internal_activity
    assert auto_refills == []
    assert successful_calls == []


def test_parasail_liberty_billing_markers_fail_closed() -> None:
    client, key = _client_and_key()

    missing_route = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "parasail/liberty-2.0",
            "estimated_input_tokens": 10,
            "max_output_tokens": 10,
            "idempotency_key": "req-missing-partner-route",
        },
    )
    assert missing_route.status_code == 400

    missing_prefix = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
            "estimated_input_tokens": 10,
            "max_output_tokens": 10,
            "route_type": (f"{PARASAIL_LIBERTY_2_0_INTERNAL_ROUTE_PREFIX}advisor.worker"),
            "idempotency_key": "req-untrusted-internal-marker",
        },
    )
    assert missing_prefix.status_code == 400

    byok = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "parasail/liberty-2.0",
            "estimated_input_tokens": 10,
            "max_output_tokens": 10,
            "route_type": PARASAIL_LIBERTY_2_0_TOP_LEVEL_ROUTE,
            "idempotency_key": "req-partner-byok",
            "provider": {"usage": "byok"},
        },
    )
    assert byok.status_code == 400
    assert "does not support BYOK" in byok.text


def test_gateway_settle_ancient_legacy_reservation_missing_typed_row_is_clean() -> None:
    store, db = make_fake_store()
    ws = "ws_gcp_ancient_legacy_settle"
    store._write_entity("workspace", ws, Workspace(id=ws, name="GCP", owner_user_id="u"))
    store._write_entity(
        "credit",
        ws,
        CreditAccount(workspace_id=ws),
    )
    _raw, api_key = store.create_api_key(
        workspace_id=ws,
        name="gateway legacy",
        creator_user_id="u",
    )
    model = MODELS["anthropic/claude-opus-4.7"]
    endpoint = default_endpoint_for_model(model)
    assert endpoint is not None
    auth = store.create_gateway_authorization(
        workspace_id=ws,
        key_hash=api_key.hash,
        model_id=model.id,
        provider=endpoint.provider,
        usage_type="Credits",
        estimated_microdollars=100_000,
        credit_reservation_id="legacy-reservation-never-in-typed",
        key_reserved_microdollars=0,
        requested_model_id=model.id,
        candidate_model_ids=[model.id],
        region="us-central1",
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
    )
    assert auth.credit_reservation_id not in db.reservations
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"), configure_store_arg=False, init_observability=False
        )
    )

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth.id,
            "selected_endpoint": endpoint.id,
            "actual_input_tokens": 1,
            "actual_output_tokens": 1,
            "request_id": "ancient-legacy-settle",
        },
    )

    assert settle.status_code == 200, settle.text
    assert settle.json()["data"] == {
        "timing": settle.json()["data"]["timing"],
        "authorization_id": auth.id,
        "settled": False,
        "already_settled": True,
        "disposition": "intent_durable",
        "finalization_outcome": "pending",
    }
    assert auth.credit_reservation_id not in db.reservations


def test_gateway_settle_can_bill_authorized_fallback_model() -> None:
    client, key = _client_and_key()
    STORE.upsert_byok_provider(
        workspace_id=key["workspace_id"],
        provider="mistral",
        secret_ref="env://MISTRAL_API_KEY",  # noqa: S106 - provider secret ref, not a secret.
        key_hint="mis...1234",
    )

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "anthropic/claude-opus-4.7",
            "models": ["mistralai/mistral-small-2603"],
            "estimated_input_tokens": 20_000,
            "max_output_tokens": 10_000,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["model"] == "anthropic/claude-opus-4.7"
    assert auth_data["limit_usage_type"] == "Credits"
    route_models = [item["model"] for item in auth_data["route_candidates"]]
    assert route_models[0] == "anthropic/claude-opus-4.7"
    assert "mistralai/mistral-small-2603" in route_models
    mistral_byok = next(
        item
        for item in auth_data["route_candidates"]
        if item["model"] == "mistralai/mistral-small-2603" and item["usage_type"] == "BYOK"
    )
    assert mistral_byok["byok_secret_ref"] is None

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "selected_endpoint": mistral_byok["endpoint_id"],
            "actual_input_tokens": 12_345,
            "actual_output_tokens": 6_789,
            "request_id": "gw-fallback-mistral",
            "elapsed_seconds": 1.5,
        },
    )

    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    expected_cost = cost_microdollars(MODELS["mistralai/mistral-small-2603"], 12_345, 6_789)
    assert data["model"] == "mistralai/mistral-small-2603"
    assert data["provider"] == "mistral"
    assert data["usage_type"] == "BYOK"
    assert data["limit_usage_type"] == "Credits"
    assert data["cost_microdollars"] == expected_cost

    generation = STORE.get_generation(data["generation_id"])
    assert generation is not None
    assert generation.model == "mistralai/mistral-small-2603"
    assert generation.usage_type == "BYOK"
    assert generation.total_cost_microdollars == expected_cost

    money = STORE.credit_money[key["workspace_id"]]
    refreshed_key = STORE.get_key_by_hash(key["hash"])
    assert refreshed_key is not None
    assert money.reserved_microdollars == 0
    assert money.total_usage_microdollars == 0
    assert refreshed_key.reserved_microdollars == 0
    assert refreshed_key.usage_microdollars == 0
    assert refreshed_key.byok_usage_microdollars == expected_cost


def test_gateway_uses_legacy_gemini_envelope_identity_for_ai_studio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "google/gemini-3.6-flash", "google-ai-studio", author="google-ai-studio",
        usage_type="BYOK", upstream_id="gemini-3.6-flash",
    )
    client, key = _client_and_key()
    STORE.upsert_byok_provider(
        workspace_id=key["workspace_id"],
        provider="gemini",
        secret_ref="env://GEMINI_API_KEY",  # noqa: S106 - provider secret ref.
        key_hint="AIza...1234",
    )

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "google/gemini-3.6-flash",
            "provider": {"only": ["google-ai-studio"], "usage": "byok"},
            "estimated_input_tokens": 10,
            "max_output_tokens": 10,
        },
    )

    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["provider"] == "google-ai-studio"
    assert data["usage_type"] == "BYOK"
    assert data["limit_usage_type"] == "BYOK"
    assert data["byok_provider"] == "gemini"
    assert data["byok_secret_ref"] is None
    assert {row["provider"] for row in data["route_candidates"]} == {"google-ai-studio"}


def test_gateway_authorize_and_settle_embeddings_model() -> None:
    # The attested-enclave prod path: authorize an embedding model (which is
    # supports_chat=False), then settle it billing INPUT tokens only.
    client, key = _client_and_key()

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "openai/text-embedding-3-large",
            "estimated_input_tokens": 1_000,
            # Embeddings have no completion; the enclave sends the schema
            # minimum (1). Completion price is 0, so the estimate is unaffected.
            "max_output_tokens": 1,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["model"] == "openai/text-embedding-3-large"
    assert auth_data["limit_usage_type"] == "Credits"
    credits = next(
        item
        for item in auth_data["route_candidates"]
        if item["provider"] == "openai" and item["usage_type"] == "Credits"
    )

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "selected_endpoint": credits["endpoint_id"],
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 0,
            "request_id": "gw-embeddings-openai",
            "elapsed_seconds": 0.2,
        },
    )
    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    expected_cost = cost_microdollars(MODELS["openai/text-embedding-3-large"], 1_000, 0)
    assert data["model"] == "openai/text-embedding-3-large"
    assert data["provider"] == "openai"
    assert data["cost_microdollars"] == expected_cost

    generation = STORE.get_generation(data["generation_id"])
    assert generation is not None
    assert generation.tokens_prompt == 1_000
    assert generation.tokens_completion == 0


def test_gateway_validate_checks_key_without_reserving_or_recording_usage() -> None:
    client, key = _client_and_key()

    validate = client.post(
        "/v1/internal/gateway/validate",
        json={"api_key_hash": key["hash"], "route_type": "responses.input_tokens"},
    )

    assert validate.status_code == 200, validate.text
    assert validate.json()["data"] == {
        "workspace_id": key["workspace_id"],
        "api_key_hash": key["hash"],
        "route_type": "responses.input_tokens",
        "lenient": False,
    }
    refreshed_key = STORE.get_key_by_hash(key["hash"])
    money = STORE.credit_money[key["workspace_id"]]
    assert refreshed_key is not None
    assert refreshed_key.reserved_microdollars == 0
    assert refreshed_key.usage_microdollars == 0
    assert money.reserved_microdollars == 0
    assert not STORE.generation_store.generations


def test_gateway_settle_rejects_unlisted_fallback_without_charge_or_generation() -> None:
    client, key = _client_and_key()
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 500,
            "max_output_tokens": 200,
        },
    )
    assert authorize.status_code == 200, authorize.text

    rejected = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": authorize.json()["data"]["authorization_id"],
            "model": "meta-llama/llama-3.1-8b-instruct",
            "actual_input_tokens": 500,
            "actual_output_tokens": 200,
        },
    )

    assert rejected.status_code == 400
    assert rejected.json()["error"]["type"] == "bad_request"
    assert not STORE.generation_store.generations
    money = STORE.credit_money[key["workspace_id"]]
    refreshed_key = STORE.get_key_by_hash(key["hash"])
    assert refreshed_key is not None
    assert money.total_usage_microdollars == 0
    assert refreshed_key.usage_microdollars == 0
    assert refreshed_key.byok_usage_microdollars == 0


def test_gateway_refund_records_provider_benchmark_without_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_routes(monkeypatch, "deepseek/deepseek-v4-flash")
    for usage_type in ("Credits", "BYOK"):
        serve_on_fixture_route(
            monkeypatch, "deepseek/deepseek-v4-flash", "deepseek", author="deepseek",
            usage_type=usage_type, upstream_id="deepseek-v4-flash",
        )
    client, key = _client_and_key()
    STORE.upsert_byok_provider(
        workspace_id=key["workspace_id"],
        provider="deepseek",
        secret_ref="env://DEEPSEEK_API_KEY",  # noqa: S106 - provider secret ref, not a secret.
        key_hint="dee...1234",
    )
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "deepseek/deepseek-v4-flash",
            "estimated_input_tokens": 500,
            "max_output_tokens": 200,
            "region": "europe-west4",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]

    refund = client.post(
        "/v1/internal/gateway/refund",
        json={
            "authorization_id": auth_data["authorization_id"],
            "selected_model": "deepseek/deepseek-v4-flash",
            "actual_input_tokens": 500,
            "actual_output_tokens": 0,
            "elapsed_seconds": 0.4,
            "streamed": True,
            "error_status": 503,
            "error_type": "provider_error",
        },
    )

    assert refund.status_code == 200, refund.text
    assert not STORE.generation_store.generations
    samples = STORE.provider_benchmark_samples()
    assert len(samples) == 1
    sample = samples[0]
    assert sample.status == "error"
    assert sample.model == "deepseek/deepseek-v4-flash"
    assert sample.provider == "deepseek"
    assert sample.region == "europe-west4"
    assert sample.error_status == 503
    assert sample.error_type == "provider_error"
    assert sample.total_cost_microdollars == 0
    assert sample.streamed is True


def _count_declined_one_commit(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    declined = SpannerStore.typed_settle_one_commit_result
    calls: list[int] = []

    def count_declined(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return declined(self, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "typed_settle_one_commit_result", count_declined)
    return calls


def _declined_refund_payload(auth: Any) -> dict[str, Any]:
    return {
        "authorization_id": auth.id,
        "selected_endpoint": auth.endpoint_id,
        "actual_input_tokens": 500,
        "actual_output_tokens": 0,
        "elapsed_seconds": 0.4,
        "streamed": True,
        "error_status": 503,
        "error_type": "provider_error",
    }


def _assert_refund_benchmark_sample(sample: Any, auth: Any) -> None:
    assert isinstance(sample, ProviderBenchmarkSample)
    assert sample.status == "error"
    assert sample.model == auth.model_id
    assert sample.provider == auth.provider
    assert sample.region == auth.region
    assert sample.workspace_id == auth.workspace_id
    assert sample.input_tokens == 500
    assert sample.output_tokens == 0
    assert sample.elapsed_milliseconds == 400
    assert sample.streamed is True
    assert sample.error_status == 503
    assert sample.error_type == "provider_error"
    assert sample.total_cost_microdollars == 0


def _assert_two_commit_refund_state(
    data: dict[str, Any],
    db: Any,
    auth: Any,
    *,
    settle_outbox_enabled: bool,
) -> None:
    assert data["authorization_id"] == auth.id
    assert data["settled"] is True
    assert data["disposition"] == "finalized"
    assert data["finalization_outcome"] == "refunded"
    assert data["generation_id"] is None
    assert data["cost_microdollars"] == 0
    assert db.gateway_authorizations[auth.id]["settled"] is True
    assert db.gateway_authorizations[auth.id]["finalization_outcome"] == "refunded"
    reservation = db.reservations[auth.credit_reservation_id]
    assert reservation["settled"] is True
    assert reservation["actual_micro"] == 0
    credit = db.typed[CREDIT_BALANCE_TABLE][(auth.workspace_id, 0)]
    assert credit["reserved"] == 0
    assert credit["total_usage"] == 0
    key_limit = db.typed[KEY_LIMIT_TABLE][(auth.key_hash, 0)]
    assert key_limit["reserved"] == 0
    assert key_limit["usage"] == 0
    if settle_outbox_enabled:
        assert db.settle_outbox[(auth.id, "refund")]["status"] == "done"
    else:
        assert not db.settle_outbox
    assert not db.generation_records
    assert not db.operational_analytics_outbox


@pytest.mark.parametrize("settle_outbox_enabled", [True, False])
def test_gateway_two_commit_refund_without_background_tasks_records_one_benchmark(
    scenario: Any,
    monkeypatch: pytest.MonkeyPatch,
    settle_outbox_enabled: bool,
) -> None:
    _store, db, auth, _app = scenario
    declined_calls = _count_declined_one_commit(monkeypatch)
    real_record = gateway_routes._record_refund_benchmark_safely
    deliveries: list[tuple[ProviderBenchmarkSample, str]] = []

    def record_delivery(sample: ProviderBenchmarkSample, authorization_id: str) -> None:
        deliveries.append((sample, authorization_id))
        real_record(sample, authorization_id)

    monkeypatch.setattr(gateway_routes, "_record_refund_benchmark_safely", record_delivery)
    body = GatewaySettleRequest.model_validate(_declined_refund_payload(auth))

    result = gateway_routes._settle_gateway_authorization(
        body,
        success=False,
        settings=Settings(environment="test", settle_outbox_enabled=settle_outbox_enabled),
        background_tasks=None,
    )

    assert len(declined_calls) == (1 if settle_outbox_enabled else 0)
    _assert_two_commit_refund_state(
        result["data"], db, auth, settle_outbox_enabled=settle_outbox_enabled,
    )
    assert len(deliveries) == 1
    sample, delivered_auth_id = deliveries[0]
    assert delivered_auth_id == auth.id
    _assert_refund_benchmark_sample(sample, auth)
    assert len(db.analytics_outbox) == 1
    row = db.analytics_outbox[0]
    assert row["event_id"] == sample.id
    assert json.loads(row["payload"]) == json.loads(json_body(sample))


@pytest.mark.parametrize("settle_outbox_enabled", [True, False])
def test_gateway_two_commit_refund_benchmark_scheduling_failure_still_succeeds(
    scenario: Any,
    monkeypatch: pytest.MonkeyPatch,
    settle_outbox_enabled: bool,
) -> None:
    _store, db, auth, _app = scenario
    declined_calls = _count_declined_one_commit(monkeypatch)
    scheduled: list[tuple[BackgroundTasks, Any, tuple[Any, ...], dict[str, Any]]] = []

    def fail_defer(
        background_tasks: BackgroundTasks,
        task: Any,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        scheduled.append((background_tasks, task, args, kwargs))
        raise RuntimeError("background task queue unavailable")

    monkeypatch.setattr(gateway_routes, "defer_post_commit", fail_defer)
    app = create_app(
        Settings(environment="test", settle_outbox_enabled=settle_outbox_enabled),
        configure_store_arg=False,
        init_observability=False,
    )
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post("/v1/internal/gateway/refund", json=_declined_refund_payload(auth))

    assert len(declined_calls) == (1 if settle_outbox_enabled else 0)
    assert response.status_code == 200, response.text
    assert len(scheduled) == 1
    bg_tasks, task, args, kwargs = scheduled[0]
    assert isinstance(bg_tasks, BackgroundTasks)
    assert task is gateway_routes._record_refund_benchmark_safely
    assert kwargs == {}
    assert len(args) == 2
    sample, scheduled_auth_id = args
    assert scheduled_auth_id == auth.id
    _assert_refund_benchmark_sample(sample, auth)
    _assert_two_commit_refund_state(
        response.json()["data"], db, auth, settle_outbox_enabled=settle_outbox_enabled,
    )
    assert db.analytics_outbox == []


def test_gateway_missing_byok_primary_uses_prepaid_endpoint() -> None:
    client, key = _client_and_key()
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "mistralai/mistral-small-2603",
            "models": ["anthropic/claude-opus-4.7"],
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 1_000,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth_data = authorize.json()["data"]
    assert auth_data["model"] == "mistralai/mistral-small-2603"
    assert auth_data["usage_type"] == "Credits"
    assert auth_data["limit_usage_type"] == "Credits"
    assert auth_data["credit_reservation_id"]
    route_models = [item["model"] for item in auth_data["route_candidates"]]
    assert route_models[0] == "mistralai/mistral-small-2603"
    assert "anthropic/claude-opus-4.7" in route_models
    selected_endpoint_id = next(
        item["endpoint_id"]
        for item in auth_data["route_candidates"]
        if item["model"] == "anthropic/claude-opus-4.7" and item["usage_type"] == "Credits"
    )

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth_data["authorization_id"],
            "selected_model": "anthropic/claude-opus-4.7",
            "selected_endpoint": selected_endpoint_id,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 1_000,
            "request_id": "gw-fallback-credit",
        },
    )

    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    selected_endpoint = endpoint_for_id(selected_endpoint_id)
    assert selected_endpoint is not None
    expected_cost = token_cost_microdollars(
        1_000, selected_endpoint.prompt_price_microdollars_per_million_tokens
    ) + token_cost_microdollars(
        1_000, selected_endpoint.completion_price_microdollars_per_million_tokens
    )
    assert data["model"] == "anthropic/claude-opus-4.7"
    assert data["usage_type"] == "Credits"
    assert data["cost_microdollars"] == expected_cost

    money = STORE.credit_money[key["workspace_id"]]
    refreshed_key = STORE.get_key_by_hash(key["hash"])
    assert refreshed_key is not None
    assert money.reserved_microdollars == 0
    assert money.total_usage_microdollars == expected_cost
    assert refreshed_key.usage_microdollars == expected_cost
    assert refreshed_key.byok_usage_microdollars == 0


def test_gateway_byok_preference_without_workspace_config_is_rejected() -> None:
    client, key = _client_and_key()

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "mistralai/mistral-small-2603",
            "provider": {"usage": "byok"},
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 1_000,
        },
    )

    assert authorize.status_code == 400
    assert authorize.json()["error"]["type"] == "provider_not_supported"
    assert not STORE.api_keys.gateway_authorizations
    assert not STORE.api_keys.reservations


def test_gateway_prepaid_route_does_not_return_byok_secret_even_if_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_routes(monkeypatch, "moonshotai/kimi-k2.6")
    for usage_type in ("Credits", "BYOK"):
        serve_on_fixture_route(
            monkeypatch, "moonshotai/kimi-k2.6", "kimi", author="kimi",
            usage_type=usage_type, upstream_id="kimi-k2.6",
        )
    client, key = _client_and_key()
    STORE.upsert_byok_provider(
        workspace_id=key["workspace_id"],
        provider="kimi",
        secret_ref="env://KIMI_API_KEY",  # noqa: S106 - provider secret ref, not a secret.
        key_hint="kim...1234",
    )

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "moonshotai/kimi-k2.6",
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 1_000,
        },
    )

    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["usage_type"] == "Credits"
    assert data["byok_secret_ref"] is None
    assert data["byok_key_hint"] is None
    assert data["byok_encrypted_secret"] is None
    assert data["route_candidates"][0]["byok_secret_ref"] is None
    assert data["route_candidates"][0]["byok_encrypted_secret"] is None
    assert [item["usage_type"] for item in data["route_candidates"]][:2] == ["Credits", "BYOK"]
    # Kimi direct is the stable prepaid route. Together and other secondary
    # routes are live-discovered and must disappear when the provider stops
    # advertising this model as started serverless capacity.
    assert "kimi" in {item["provider"] for item in data["route_candidates"]}


def test_gateway_can_prefer_byok_endpoint_for_dual_mode_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_routes(monkeypatch, "moonshotai/kimi-k2.6")
    for usage_type in ("Credits", "BYOK"):
        serve_on_fixture_route(
            monkeypatch, "moonshotai/kimi-k2.6", "kimi", author="kimi",
            usage_type=usage_type, upstream_id="kimi-k2.6",
        )
    client, key = _client_and_key()
    STORE.upsert_byok_provider(
        workspace_id=key["workspace_id"],
        provider="kimi",
        secret_ref="env://KIMI_API_KEY",  # noqa: S106 - provider secret ref, not a secret.
        key_hint="kim...1234",
    )

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": "moonshotai/kimi-k2.6",
            "provider": {"usage": "byok"},
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 1_000,
        },
    )

    assert authorize.status_code == 200, authorize.text
    data = authorize.json()["data"]
    assert data["usage_type"] == "BYOK"
    assert data["candidate_cost_reporting"] is False
    assert data["limit_usage_type"] == "BYOK"
    assert data["credit_reservation_id"] is None
    assert data["byok_secret_ref"] is None
    assert data["byok_key_hint"] == "kim...1234"
    assert data["route_candidates"] == [
        {
            "endpoint_id": data["endpoint_id"],
            "model": "moonshotai/kimi-k2.6",
            "upstream_model": "kimi-k2.6",
            "provider": "kimi",
            "provider_name": "Kimi",
            "inference_location": data["inference_location"],
            "usage_type": "BYOK",
            "byok_secret_ref": None,
            "byok_encrypted_secret": None,
            "byok_cache_key": None,
            "byok_key_hint": "kim...1234",
            "byok_provider": "kimi",
            "region": "us-central1",
        }
    ]

    endpoint = MODEL_ENDPOINTS[data["endpoint_id"]]
    monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, replace(
        endpoint, prompt_price_microdollars_per_million_tokens=2_000_000,
        completion_price_microdollars_per_million_tokens=5_000_000,
    ))
    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": data["authorization_id"],
            "selected_endpoint": data["endpoint_id"],
            "actual_input_tokens": 2_000,
            "actual_output_tokens": 1_000,
            "request_id": "gw-kimi-byok",
        },
    )

    assert settle.status_code == 200, settle.text
    settled = settle.json()["data"]
    assert settled["usage_type"] == "BYOK"
    assert settled["cost_microdollars"] == 9_000
    assert settled["provider"] == "kimi"
    generation = STORE.get_generation(settled["generation_id"])
    assert generation is not None
    assert generation.usage_type == "BYOK"
    assert generation.provider == "kimi"
