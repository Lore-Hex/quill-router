"""Operator jurisdiction is a default routing preference, not a model block."""

from dataclasses import replace
from typing import Any

import pytest
from fastapi import HTTPException

from tests.fixture_routes import serve_on_fixture_route
from trusted_router import routing
from trusted_router.catalog import MODELS, PROVIDERS
from trusted_router.catalog_data import PROVIDER_JURISDICTION_CN, ModelEndpoint
from trusted_router.config import Settings

MODEL = "deepseek/unit-host-preference"


def test_operator_floor_covers_catalog_and_survives_model_exceptions() -> None:
    operators = {
        slug for slug, provider in PROVIDERS.items()
        if provider.provider_headquarters_country == PROVIDER_JURISDICTION_CN
    }
    assert "deepseek" in operators
    platforms = {"baidu", "byteplus", "kimi", "minimax", "siliconflow", "streamlake", "tencent", "zai"}
    assert platforms <= PROVIDERS.keys()
    operators.update(platforms)
    floors = routing._PREPAID_PROVIDER_MIN_RANK
    assert {slug for slug, rank in floors.items() if rank >= 4_000} == operators
    # A model-specific exception replaces, rather than adds to, the floor.
    for overrides in routing._MODEL_PROVIDER_PREFERENCE.values():
        assert operators.isdisjoint(overrides)
        assert max(overrides.values(), default=0) < 4_000


@pytest.fixture
def routes(monkeypatch: pytest.MonkeyPatch) -> list[ModelEndpoint]:
    ranks = {"deepseek": 0, "deepinfra": 1, "venice": 2, "chutes": 2_000}
    monkeypatch.setattr(routing, "measured_provider_rank", lambda provider, sort: ranks[provider])
    monkeypatch.setattr(routing, "workload_ranks", lambda *args: {
        sort: ranks for sort in ("default", "latency", "throughput")
    })
    return [
        serve_on_fixture_route(
            monkeypatch, MODEL, host, author="deepseek",
            prompt_price_microdollars_per_million_tokens=(i + 1) * 100_000,
        )
        for i, host in enumerate(ranks)
    ]


@pytest.mark.parametrize(
    ("preferences", "expected"),
    [
        ({}, ["deepinfra", "venice", "chutes", "deepseek"]),
        ({"order": ["deepseek"]}, ["deepseek", "deepinfra", "venice", "chutes"]),
        ({"only": ["deepseek"]}, ["deepseek"]),
        ({"allow_fallbacks": False}, ["deepinfra"]),
    ],
)
def test_default_and_caller_choices(
    routes: list[ModelEndpoint], preferences: dict[str, Any], expected: list[str],
) -> None:
    candidates = routing.chat_route_endpoint_candidates(
        {"model": MODEL, "provider": preferences}, Settings(environment="test"),
    )
    assert [endpoint.provider for _, endpoint in candidates] == expected


def test_pinned_host_cannot_bypass_privacy(routes: list[ModelEndpoint]) -> None:
    with pytest.raises(HTTPException) as refused:
        routing.chat_route_endpoint_candidates(
            {"model": MODEL, "provider": {"min_privacy": "confidential", "only": ["deepseek"]}},
            Settings(environment="test"),
        )
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["type"] == "model_not_supported"


@pytest.mark.parametrize("sort", ["price", "latency", "throughput"])
def test_explicit_sort_wins(routes: list[ModelEndpoint], sort: str) -> None:
    candidates = routing.chat_route_endpoint_candidates(
        {"model": MODEL, "provider": {"sort": sort}}, Settings(environment="test"),
    )
    assert candidates[0][1].provider == "deepseek"


def test_mixed_modes_keep_prepaid_and_byok_together(routes: list[ModelEndpoint]) -> None:
    twin = replace(routes[0], usage_type="BYOK")
    prefs = routing.RoutePreferences()
    model = MODELS[MODEL]
    mixed = [(model, route) for route in (routes[0], twin, routes[1])]
    ordered = routing._sort_endpoint_candidates(mixed, prefs)
    assert [route for _, route in ordered] == [routes[1], routes[0], twin]
    assert routing._sort_endpoint_candidates(mixed[1:], prefs) == mixed[1:]


def test_byok_and_model_order_unchanged(
    routes: list[ModelEndpoint], monkeypatch: pytest.MonkeyPatch,
) -> None:
    byok = [(MODELS[MODEL], replace(route, usage_type="BYOK")) for route in routes]
    assert routing._sort_endpoint_candidates(byok, routing.RoutePreferences())[0][1].provider == "deepseek"
    primary = "deepseek/unit-direct-only"
    serve_on_fixture_route(monkeypatch, primary, "deepseek", author="deepseek")
    candidates = routing.chat_route_endpoint_candidates(
        {"model": primary, "models": [MODEL]}, Settings(environment="test"),
    )
    assert [(model.id, route.provider) for model, route in candidates[:2]] == [
        (primary, "deepseek"), (MODEL, "deepinfra"),
    ]
