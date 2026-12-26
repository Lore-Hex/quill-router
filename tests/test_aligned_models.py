"""The aligned-only path: what the router lists, selects and acknowledges."""

import dataclasses

import pytest

from trusted_router.aligned_models import is_aligned_model, is_aligned_route
from trusted_router.catalog import MODELS, endpoints_for_model

UNCENSORED = "z-ai/glm-5-3-flash-uncensored"
LAB_MODEL = "anthropic/claude-haiku-4.5"


def _authorize(client, user_headers, **more):
    key = client.post("/v1/keys", headers=user_headers, json={"name": "aligned", "limit": 10}).json()["data"]
    return client.post("/internal/gateway/authorize", json={
        "api_key_hash": key["hash"], "model": LAB_MODEL, "route_type": "chat.completions",
        "estimated_input_tokens": 100, "max_output_tokens": 100, **more,
    })


@pytest.mark.parametrize("name", [
    "GLM Uncensored", "GLM Abliterated", "Kimi obliterated", "Gemma HERETIC", "x jailbroken", "x unfiltered",
])
def test_a_name_that_says_refusals_were_removed_is_never_aligned(name):
    model = MODELS[LAB_MODEL]
    assert is_aligned_model(model)
    assert not is_aligned_model(dataclasses.replace(model, name=name))


def test_a_new_author_is_out_until_reviewed():
    assert not is_aligned_model(dataclasses.replace(MODELS[LAB_MODEL], id="new-lab/chat"))


def test_a_route_is_out_when_its_host_serves_an_uncensored_variant():
    model = MODELS[LAB_MODEL]
    endpoint = endpoints_for_model(LAB_MODEL)[0]
    assert is_aligned_route(model, endpoint)
    assert not is_aligned_route(model, dataclasses.replace(endpoint, upstream_id="haiku-abliterated"))


def test_the_public_list_marks_every_model(client):
    rows = {row["id"]: row["trustedrouter"]["aligned"] for row in client.get("/v1/models").json()["data"]}
    assert rows[LAB_MODEL] is True
    assert rows[UNCENSORED] is False
    assert not [name for name, aligned in rows.items() if aligned and ("uncensored" in name or "ablit" in name)]


def test_an_aligned_request_is_acknowledged_and_an_ordinary_one_is_not(client, user_headers):
    aligned = _authorize(client, user_headers, aligned_only=True)
    assert aligned.status_code == 200, aligned.text
    assert aligned.json()["data"]["aligned_only"] is True
    assert "aligned_only" not in _authorize(client, user_headers).json()["data"]


@pytest.mark.parametrize("more", [
    {"model": UNCENSORED},
    {"model": UNCENSORED, "provider": {"data_collection": "deny"}},
])
def test_an_uncensored_model_is_refused(client, user_headers, more):
    assert _authorize(client, user_headers, **more).status_code == 200
    refused = _authorize(client, user_headers, aligned_only=True, **more)
    assert refused.status_code == 400, refused.text


@pytest.mark.parametrize("pool", ["trustedrouter/eu", "trustedrouter/zdr", "trustedrouter/auto"])
def test_pools_and_fallbacks_only_offer_aligned_models(client, user_headers, pool):
    reply = _authorize(client, user_headers, aligned_only=True, model=pool, models=[UNCENSORED])
    assert reply.status_code == 200, reply.text
    data = reply.json()["data"]
    names = {data["model"], *(candidate["model"] for candidate in data["route_candidates"])}
    assert names and all(is_aligned_model(MODELS[name]) for name in names)
    assert data["aligned_only"] is True


def test_a_key_cannot_replay_an_ordinary_authorization_as_aligned(client, user_headers):
    key = client.post("/v1/keys", headers=user_headers, json={"name": "aligned", "limit": 10}).json()["data"]
    body = {"api_key_hash": key["hash"], "model": LAB_MODEL, "route_type": "chat.completions",
            "estimated_input_tokens": 100, "max_output_tokens": 100, "idempotency_key": "one-key"}
    assert client.post("/internal/gateway/authorize", json=body).status_code == 200
    assert client.post("/internal/gateway/authorize", json={**body, "aligned_only": True}).status_code == 409


def test_a_caller_cannot_turn_it_on_as_a_provider_option(client, user_headers):
    assert _authorize(client, user_headers, provider={"aligned_only": True}).status_code == 400
