"""A name that is no model is called unknown, and a near miss is named.

A customer sent ``deepseek/deepseek-v4.1-...`` for a model listed as
``deepseek/deepseek-v4-1-...`` and was told that the model "does not support
chat completions". The name stays refused; the answer now says what is wrong.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi import HTTPException

from trusted_router import routing
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, Model
from trusted_router.config import Settings

SETTINGS = Settings(environment="test")
CHAT = "openai/gpt-oss-20b"
EMBEDDING = "openai/text-embedding-3-small"
LIST = "GET /v1/models lists the exact IDs"

Resolver = Callable[[dict[str, Any], Settings], Any]
CHAT_RESOLVERS: list[Resolver] = [routing.chat_route_candidates, routing.chat_route_endpoint_candidates]


def _refusal(resolver: Resolver, model_id: str) -> str:
    with pytest.raises(HTTPException) as caught:
        resolver({"model": model_id}, SETTINGS)
    assert caught.value.status_code == 400
    error = caught.value.detail["error"]
    assert error["type"] == "model_not_supported"
    return str(error["message"])


@pytest.fixture
def add(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Model]:
    """List another model on the chat model's own routes, under a new ID."""

    def add(model_id: str, *, on_sale: bool = True, **changes: Any) -> Model:
        model = replace(MODELS[CHAT], id=model_id, **changes)
        monkeypatch.setitem(MODELS, model_id, model)
        if on_sale:
            route = next(row for row in MODEL_ENDPOINTS.values() if row.model_id == CHAT)
            endpoint_id = f"{model_id}@{route.provider}/prepaid"
            monkeypatch.setitem(MODEL_ENDPOINTS, endpoint_id, replace(route, id=endpoint_id, model_id=model_id))
        return model

    return add


@pytest.mark.parametrize("resolver", CHAT_RESOLVERS)
@pytest.mark.parametrize("typed", ["vendor/solar-v4.1-flash", "vendor/solar_v4_1_flash", "Vendor/Solar-V4-1-Flash"])
def test_a_near_miss_is_refused_and_names_the_listed_id(
    add: Callable[..., Model], resolver: Resolver, typed: str,
) -> None:
    add("vendor/solar-v4-1-flash")
    assert resolver({"model": "vendor/solar-v4-1-flash"}, SETTINGS)
    assert _refusal(resolver, typed) == f"Unknown model: {typed}. Did you mean vendor/solar-v4-1-flash?"


@pytest.mark.parametrize("resolver", CHAT_RESOLVERS)
@pytest.mark.parametrize("typed", ["nope/unknown-model", "vendor/solar-v4-2-flash", "other/solar-v4-1-flash", "solar-v4.1-flash"])
def test_any_other_name_points_to_the_list(
    add: Callable[..., Model], resolver: Resolver, typed: str,
) -> None:
    add("vendor/solar-v4-1-flash")
    assert _refusal(resolver, typed) == f"Unknown model: {typed}. {LIST}"


@pytest.mark.parametrize("hidden", [
    {"internal_only": True},
    {"on_sale": False},
    {"supports_chat": False, "supports_embeddings": True},
])
def test_only_a_listed_model_that_can_serve_the_request_is_named(
    add: Callable[..., Model], hidden: dict[str, Any],
) -> None:
    add("vendor/solar-v4-1-flash", **hidden)
    typed = "vendor/solar-v4.1-flash"
    assert _refusal(routing.chat_route_endpoint_candidates, typed) == f"Unknown model: {typed}. {LIST}"


def test_two_equally_near_models_are_not_guessed_between(add: Callable[..., Model]) -> None:
    add("vendor/solar-v4-1-flash")
    add("vendor/solar-v4_1-flash")
    typed = "vendor/solar-v4.1-flash"
    assert _refusal(routing.chat_route_endpoint_candidates, typed) == f"Unknown model: {typed}. {LIST}"


def test_a_model_that_exists_keeps_the_old_answer() -> None:
    for resolver in CHAT_RESOLVERS:
        assert _refusal(resolver, EMBEDDING) == f"Model does not support chat completions: {EMBEDDING}"
    assert _refusal(routing.embeddings_route_endpoint_candidates, CHAT) == f"Model does not support embeddings: {CHAT}"
    assert _refusal(routing.rerank_route_endpoint_candidates, CHAT) == f"Model does not support rerank: {CHAT}"


def test_an_on_demand_featherless_id_is_not_called_unknown() -> None:
    # The ID can be right and only its price missing at this moment.
    model_id = "featherless/someone/some-model"
    assert _refusal(routing.chat_route_endpoint_candidates, model_id) == (
        f"Model does not support chat completions: {model_id}"
    )


def test_embeddings_and_rerank_call_it_unknown_too() -> None:
    typed = "openai/text-embedding-3.small"
    assert _refusal(routing.embeddings_route_endpoint_candidates, typed) == (
        f"Unknown model: {typed}. Did you mean {EMBEDDING}?"
    )
    # The near miss is no help to a chat request, so it is not offered there.
    assert _refusal(routing.chat_route_endpoint_candidates, typed) == f"Unknown model: {typed}. {LIST}"
    assert _refusal(routing.rerank_route_endpoint_candidates, "nope/unknown") == f"Unknown model: nope/unknown. {LIST}"
