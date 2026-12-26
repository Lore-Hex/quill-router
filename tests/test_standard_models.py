"""The standard-only path: what the router lists, selects and acknowledges."""

import dataclasses
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from trusted_router import catalog
from trusted_router.catalog import MODELS, endpoints_for_model
from trusted_router.routes.internal import gateway
from trusted_router.standard_models import is_standard_model, is_standard_route

UNCENSORED = "z-ai/glm-5-3-flash-uncensored"
LAB_MODEL = "anthropic/claude-haiku-4.5"


def _authorize(client, user_headers, **more):
    key = client.post("/v1/keys", headers=user_headers, json={"name": "standard", "limit": 10}).json()["data"]
    return client.post("/internal/gateway/authorize", json={
        "api_key_hash": key["hash"], "model": LAB_MODEL, "route_type": "chat.completions",
        "estimated_input_tokens": 100, "max_output_tokens": 100, **more,
    })


@pytest.mark.parametrize("name", [
    "GLM Uncensored", "GLM Abliterated", "Kimi obliterated", "Gemma HERETIC", "x jailbroken", "x unfiltered",
    "DeepSeek Unrestricted", "Qwen3 8B Base", "tulu-sft", "GLM base-0414", "Qwen/Qwen2.5-72B", "qwen2.5-coder-32b",
    "Qwen1.5-MoE-A2.7B",
])
def test_a_name_without_its_makers_safety_training_is_never_standard(name):
    model = MODELS[LAB_MODEL]
    assert is_standard_model(model)
    assert not is_standard_model(dataclasses.replace(model, name=name))


@pytest.mark.parametrize("name", [
    "Qwen2.5 72B Instruct", "Qwen/Qwen2.5-72B-Instruct", "qwen2.5-vl-72b-instruct", "Qwen1.5-7B-Chat", "qwen2.5-max",
    "Qwen3 8B", "database-1", "baseten/glm",
])
def test_an_ordinary_name_stays_in(name):
    assert is_standard_model(dataclasses.replace(MODELS[LAB_MODEL], name=name))


def test_a_hosts_prefix_is_reviewed_model_by_model():
    model = MODELS["cerebras/gpt-oss-120b"]
    assert is_standard_model(model)
    assert not is_standard_model(dataclasses.replace(model, id="cerebras/something-new"))


def test_a_new_author_is_out_until_reviewed():
    assert not is_standard_model(dataclasses.replace(MODELS[LAB_MODEL], id="new-lab/chat"))


def test_a_route_is_out_when_its_host_serves_an_uncensored_variant():
    model = MODELS[LAB_MODEL]
    endpoint = endpoints_for_model(LAB_MODEL)[0]
    assert is_standard_route(model, endpoint)
    assert not is_standard_route(model, dataclasses.replace(endpoint, upstream_id="haiku-abliterated"))


def test_the_public_list_marks_every_model(client):
    rows = {row["id"]: row["trustedrouter"]["standard"] for row in client.get("/v1/models").json()["data"]}
    assert rows[LAB_MODEL] is True
    assert rows[UNCENSORED] is False
    assert not [name for name, standard in rows.items() if standard and ("uncensored" in name or "ablit" in name)]


def test_the_list_never_shows_a_non_standard_endpoint(monkeypatch):
    model = MODELS[LAB_MODEL]
    endpoints = endpoints_for_model(LAB_MODEL)
    assert catalog.model_to_openrouter_shape(model)["trustedrouter"]["standard"] is True
    monkeypatch.setattr(catalog, "endpoints_for_model",
                        lambda _id: [*endpoints, dataclasses.replace(endpoints[0], upstream_id="haiku-uncensored")])
    assert catalog.model_to_openrouter_shape(model)["trustedrouter"]["standard"] is False


def test_a_replay_drops_a_route_that_left_the_list(monkeypatch):
    endpoint = endpoints_for_model(LAB_MODEL)[0]
    stored = SimpleNamespace(candidate_endpoint_ids=[endpoint.id], endpoint_id=endpoint.id, model_id=LAB_MODEL)
    monkeypatch.setattr(gateway, "_authorized_user_model_pair", lambda _authorization: None)
    assert gateway._authorization_endpoint_candidates(stored, [], standard_only=True)
    monkeypatch.setattr(gateway, "is_standard_route", lambda _model, _endpoint: False)
    assert gateway._authorization_endpoint_candidates(stored, [])
    with pytest.raises(HTTPException) as refused:
        gateway._authorization_endpoint_candidates(stored, [], standard_only=True)
    assert refused.value.status_code == 409


def test_an_on_demand_model_is_refused_without_asking_its_host(client, user_headers, monkeypatch):
    def quoted(*_args, **_kwargs):
        raise AssertionError("asked for a quote")

    monkeypatch.setattr(gateway.featherless_on_demand, "quoted", quoted)
    refused = _authorize(client, user_headers, standard_only=True, model="featherless/some-lab/some-model")
    assert refused.status_code == 400, refused.text


def test_a_standard_request_is_acknowledged_and_an_ordinary_one_is_not(client, user_headers):
    standard = _authorize(client, user_headers, standard_only=True)
    assert standard.status_code == 200, standard.text
    assert standard.json()["data"]["standard_only"] is True
    ordinary = _authorize(client, user_headers).json()["data"]
    assert "standard_only" not in ordinary and "aligned_only" not in ordinary


def test_a_gateway_that_uses_the_old_name_gets_the_same_rule(client, user_headers):
    assert _authorize(client, user_headers, aligned_only=True).json()["data"]["aligned_only"] is True
    assert _authorize(client, user_headers, aligned_only=True, model=UNCENSORED).status_code == 400
    rows = [row["trustedrouter"] for row in client.get("/v1/models").json()["data"]]
    assert all(row["aligned"] is row["standard"] for row in rows)


@pytest.mark.parametrize("more", [
    {"model": UNCENSORED},
    {"model": UNCENSORED, "provider": {"data_collection": "deny"}},
])
def test_an_uncensored_model_is_refused(client, user_headers, more):
    assert _authorize(client, user_headers, **more).status_code == 200
    refused = _authorize(client, user_headers, standard_only=True, **more)
    assert refused.status_code == 400, refused.text


@pytest.mark.parametrize("pool", ["trustedrouter/eu", "trustedrouter/zdr", "trustedrouter/auto"])
def test_pools_and_fallbacks_only_offer_standard_models(client, user_headers, pool):
    reply = _authorize(client, user_headers, standard_only=True, model=pool, models=[UNCENSORED])
    assert reply.status_code == 200, reply.text
    data = reply.json()["data"]
    names = {data["model"], *(candidate["model"] for candidate in data["route_candidates"])}
    assert names and all(is_standard_model(MODELS[name]) for name in names)
    assert data["standard_only"] is True


def test_a_key_cannot_replay_an_ordinary_authorization_as_standard(client, user_headers):
    key = client.post("/v1/keys", headers=user_headers, json={"name": "standard", "limit": 10}).json()["data"]
    body = {"api_key_hash": key["hash"], "model": LAB_MODEL, "route_type": "chat.completions",
            "estimated_input_tokens": 100, "max_output_tokens": 100, "idempotency_key": "one-key"}
    assert client.post("/internal/gateway/authorize", json=body).status_code == 200
    assert client.post("/internal/gateway/authorize", json={**body, "standard_only": True}).status_code == 409


def test_a_caller_cannot_turn_it_on_as_a_provider_option(client, user_headers):
    assert _authorize(client, user_headers, provider={"standard_only": True}).status_code == 400
