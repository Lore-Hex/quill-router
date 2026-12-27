"""Which models `trustedrouter/auto`, `/cheap` and `/fast` choose, and in what order."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from trusted_router import catalog, choose_catalog, dashboard, routing_candidates
from trusted_router.authorize_candidates import available_from_gateway
from trusted_router.catalog import (
    MODEL_ENDPOINTS,
    MODELS,
    endpoint_privacy_tier,
    endpoints_for_model,
    model_to_openrouter_shape,
)
from trusted_router.catalog_data import (
    CHEAP_MODEL_ID,
    DEFAULT_AUTO_MODEL_ORDER,
    GRADE_MEMBERS,
    PRIVACY_TIER_ZERO_RETENTION,
    ModelEndpoint,
)
from trusted_router.config import Settings
from trusted_router.enclave_regions import ENCLAVE_REGIONS
from trusted_router.routing import chat_route_endpoint_candidates
from trusted_router.routing_candidates import (
    FAST_MODEL_ORDER,
    auto_candidate_models,
    cheap_candidate_models,
    fast_candidate_models,
)
from trusted_router.workspace_origin_policy import eligible_candidates

GRADED = {member for grade in GRADE_MEMBERS.values() for member in grade}


def _routes(model_id: str) -> list[ModelEndpoint]:
    return [endpoint for endpoint in endpoints_for_model(model_id) if endpoint.usage_type == "Credits"]


def _price(model_id: str, *, window: int = 0) -> int:
    return min(
        endpoint.prompt_price_microdollars_per_million_tokens
        + endpoint.completion_price_microdollars_per_million_tokens
        for endpoint in _routes(model_id)
        if not window or endpoint.effective_context_length(MODELS[model_id]) >= window
    )


def _dearest(endpoints: Iterable[ModelEndpoint]) -> int:
    """The highest output price, long prompts included: it sets the credit hold."""
    return max(
        price
        for endpoint in endpoints
        for price in (
            endpoint.completion_price_microdollars_per_million_tokens,
            *(tier.completion_price_microdollars_per_million_tokens for tier in endpoint.price_tiers),
        )
    )


# --- cheap --------------------------------------------------------------------


@pytest.mark.provider_health
def test_cheap_is_eight_graded_models_of_eight_labs_by_price() -> None:
    ids = [model.id for model in cheap_candidate_models()]
    assert len(ids) == 8
    assert set(ids) <= GRADED
    labs = [model_id.split("/", 1)[0] for model_id in ids]
    assert len(set(labs)) == len(labs), "one provider's trouble must not empty the pool"
    window = MODELS[CHEAP_MODEL_ID].context_length
    prices = [_price(model_id, window=window) for model_id in ids]
    assert prices == sorted(prices)
    assert prices[0] > 0
    # The alias advertises one window, whichever member answers.
    assert min(MODELS[model_id].context_length for model_id in ids) >= window
    advertised = model_to_openrouter_shape(MODELS[CHEAP_MODEL_ID])
    assert advertised["trustedrouter"]["auto_candidates"] == ids
    # The credit of a new account holds 4,000 tokens in and 8,192 out at any host.
    assert max(
        endpoint.prompt_price_microdollars_per_million_tokens * 4_000
        + endpoint.completion_price_microdollars_per_million_tokens * 8_192
        for model_id in ids for endpoint in _routes(model_id)
    ) < 30_000 * 1_000_000


@pytest.fixture
def two_labs(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """A catalog of our own: each offer is (model, input price, output price, other values)."""
    model = MODELS[CHEAP_MODEL_ID]
    route = next(endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.usage_type == "Credits")

    def install(*offers: tuple[Any, ...], graded: tuple[str, ...] | None = None) -> None:
        ids = tuple(dict.fromkeys(offer[0] for offer in offers))
        monkeypatch.setattr(routing_candidates, "MODELS", {
            CHEAP_MODEL_ID: model,
            **{model_id: replace(model, id=model_id, provider="openai", context_length=1_000_000) for model_id in ids},
        })
        monkeypatch.setattr(routing_candidates, "MODEL_ENDPOINTS", {
            str(number): replace(
                route, **{
                    "id": str(number), "model_id": model_id, "context_length": 0,
                    "price_tiers": (), "catalog_valid_until": None,
                    "prompt_price_microdollars_per_million_tokens": prompt,
                    "completion_price_microdollars_per_million_tokens": completion,
                    **(more[0] if more else {}),
                },
            )
            for number, (model_id, prompt, completion, *more) in enumerate(offers)
        })
        monkeypatch.setattr(routing_candidates, "GRADE_MEMBERS", {"grade": ids if graded is None else graded})

    return install


def _cheap(limit: int = 8) -> list[str]:
    return [model.id for model in cheap_candidate_models(limit)]


def test_cheap_takes_the_cheapest_model_of_each_lab(two_labs: Callable[..., None]) -> None:
    two_labs(("a/dear", 50, 60), ("a/low", 10, 20), ("b/low", 5, 6), ("b/dear", 7, 8))
    assert _cheap() == ["b/low", "a/low"]
    assert [_cheap(limit) for limit in (-1, 0, 1, 2)] == [[], [], ["b/low"], ["b/low", "a/low"]]
    # The next one of the lab takes over from a model that left the catalog.
    two_labs(("a/dear", 50, 60), ("b/low", 5, 6), ("b/dear", 7, 8))
    assert _cheap() == ["b/low", "a/dear"]


def test_cheap_compares_the_lowest_price_on_sale(two_labs: Callable[..., None]) -> None:
    two_labs(("a/one", 90, 90), ("a/one", 1, 1), ("a/two", 30, 30), ("b/one", 40, 40))
    assert _cheap() == ["a/one", "b/one"]


@pytest.mark.parametrize("offer", [
    (0, 0, {}),
    (1, 1, {"usage_type": "BYOK"}),
    (1, 1, {"context_length": 8_000}),
    # One dear host sets the hold of every request.
    (1, routing_candidates.CHEAP_MAX_COMPLETION_MICRODOLLARS_PER_MILLION + 1, {}),
])
def test_cheap_leaves_out_what_cannot_serve_a_new_account(
    two_labs: Callable[..., None], offer: tuple[Any, ...],
) -> None:
    two_labs(("a/one", *offer), ("b/one", 40, 40))
    assert _cheap() == ["b/one"]


def test_cheap_leaves_out_a_model_with_one_dear_host(two_labs: Callable[..., None]) -> None:
    two_labs(("a/one", 1, 1), ("a/one", 1, 10_550_000), ("b/one", 40, 40))
    assert _cheap() == ["b/one"]


def test_cheap_ranks_by_the_price_of_the_hour(
    two_labs: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def at_peak(endpoint: ModelEndpoint) -> ModelEndpoint:
        if endpoint.model_id != "a/one":
            return endpoint
        return replace(endpoint, completion_price_microdollars_per_million_tokens=90)

    two_labs(("a/one", 1, 1), ("b/one", 40, 40))
    assert _cheap() == ["a/one", "b/one"]
    monkeypatch.setattr(catalog, "effective_endpoint", at_peak)
    assert _cheap() == ["b/one", "a/one"]


def test_cheap_takes_no_host_for_a_lab(two_labs: Callable[..., None]) -> None:
    two_labs(("openai/gpt-oss-20b", 1, 1), ("cerebras/gpt-oss-120b", 2, 2), ("b/one", 40, 40))
    assert _cheap() == ["openai/gpt-oss-20b", "b/one"]


@pytest.mark.catalog_as_built
def test_cheap_publishes_the_prices_of_its_dearest_and_cheapest_host() -> None:
    routes = [route for model in cheap_candidate_models() for route in _routes(model.id)]
    prices = [route.completion_price_microdollars_per_million_tokens for route in routes]
    lowest, highest = min(price for price in prices if price), max(prices)
    assert catalog.meta_price_range(
        catalog.meta_price_offers(CHEAP_MODEL_ID), "completion_price_microdollars_per_million_tokens"
    ) == (lowest, highest)
    shown = dashboard._model_view(MODELS[CHEAP_MODEL_ID])["completion_price"]
    assert shown == dashboard._price_values_range([lowest, highest])


def test_cheap_leaves_out_free_and_ungraded_models(two_labs: Callable[..., None]) -> None:
    """A free preview, a tiny old model or one for a single task costs least
    too. Nobody grades it."""
    two_labs(("a/one:free", 1, 1), ("c/one", 1, 1), ("b/one", 40, 40), graded=("a/one:free", "b/one"))
    assert _cheap() == ["b/one"]


# --- fast ---------------------------------------------------------------------


@pytest.mark.provider_health
def test_fast_starts_without_retention_and_spans_providers() -> None:
    """Live provider state: provider-catalog-health.yml reports it hourly, and
    the price refresh does not wait on it."""
    first_hosts = {}
    for model, endpoint in chat_route_endpoint_candidates(
        {"model": "trustedrouter/fast", "messages": []}, Settings()
    ):
        first_hosts.setdefault(model.id, endpoint)
    assert list(first_hosts) == list(FAST_MODEL_ORDER)
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_ZERO_RETENTION
        for endpoint in first_hosts.values()
    )
    assert len({endpoint.provider for endpoint in first_hosts.values()}) >= 2


def test_fast_limit() -> None:
    assert fast_candidate_models(0) == []
    assert fast_candidate_models(1) == fast_candidate_models()[:1]


# --- auto ---------------------------------------------------------------------


@pytest.mark.catalog_as_built
@pytest.mark.parametrize("floor", [None, "zdr"])
def test_auto_routes_and_advertises_its_order(floor: str | None) -> None:
    provider = {"usage": "credits"} | ({"min_privacy": floor} if floor else {})
    routes = chat_route_endpoint_candidates(
        {"model": "trustedrouter/auto", "provider": provider}, Settings()
    )
    expected = DEFAULT_AUTO_MODEL_ORDER[:2]
    assert list(dict.fromkeys(model.id for model, _endpoint in routes))[:2] == expected
    if floor:
        assert all(
            endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_ZERO_RETENTION
            for _model, endpoint in routes
        )
    advertised = model_to_openrouter_shape(MODELS["trustedrouter/auto"])
    assert advertised["trustedrouter"]["auto_candidates"][:2] == expected


@pytest.mark.catalog_as_built
@pytest.mark.live_catalog
def test_auto_spans_labs() -> None:
    """The models on sale, not the configured list. Checked here and not only
    against production, where a change showed only after its deploy."""
    assert len({model.id.split("/")[0] for model in auto_candidate_models()}) >= 5


AUTO_MAX_COMPLETION_MICRODOLLARS_PER_MILLION = 5_000_000


@pytest.mark.provider_health
def test_no_dear_route_sets_the_hold_of_every_auto_request() -> None:
    """Live prices: at most $5 per million output tokens, so that 4,096 tokens
    hold two cents and not nine."""
    dear = {
        endpoint.id: price
        for _model, endpoint in chat_route_endpoint_candidates(
            {"model": "trustedrouter/auto", "messages": []}, Settings()
        )
        if (price := _dearest([endpoint])) > AUTO_MAX_COMPLETION_MICRODOLLARS_PER_MILLION
    }
    assert not dear


@pytest.mark.provider_health
def test_auto_keeps_an_american_model_without_retention_in_every_region() -> None:
    """A workspace that takes only US hosts without retention needs one that
    each gateway reaches, and a second one where most requests go."""
    routes = eligible_candidates("us", list(chat_route_endpoint_candidates(
        {"model": "trustedrouter/auto", "provider": {"usage": "credits", "min_privacy": "zdr"}},
        Settings(),
    )))
    for region in (*ENCLAVE_REGIONS, "aws-eu-west-1", "aws-eu-west-3", "aws-eu-north-1", "azure-australiaeast"):
        hosts = {
            endpoint.provider for _model, endpoint in routes
            if available_from_gateway(endpoint, body_region=region, region=region)
        }
        assert len(hosts) >= (2 if region in ENCLAVE_REGIONS else 1), (region, hosts)


def _replacements(member: str, ladder: list[str]) -> list[str]:
    """Models of the member's lab that came out later, in the same grade or a
    better one, for no more money, and are not ahead of it in the ladder."""
    _scores, released = choose_catalog._picker_benchmarks()
    grade = {model_id: rank for rank, ids in enumerate(GRADE_MEMBERS.values()) for model_id in ids}
    if member not in released or not _routes(member):
        return []
    return [
        other for other in grade
        if other.split("/", 1)[0] == member.split("/", 1)[0]
        and other not in ladder[: ladder.index(member)]
        and other in MODELS and _routes(other)
        and other in released and released[other] > released[member]
        and grade[other] <= grade.get(member, len(GRADE_MEMBERS))
        and _price(other) <= _price(member)
        and _dearest(_routes(other)) <= AUTO_MAX_COMPLETION_MICRODOLLARS_PER_MILLION
    ]


@pytest.mark.provider_health
def test_no_lab_has_released_a_better_auto_model() -> None:
    """The ladder is chosen by hand. The day's index and prices say when it is
    out of date; provider-catalog-health.yml reports it hourly."""
    stale = {
        member: found
        for member in DEFAULT_AUTO_MODEL_ORDER
        if (found := _replacements(member, DEFAULT_AUTO_MODEL_ORDER))
    }
    assert not stale, f"auto should move to a newer release: {stale}"


@pytest.mark.parametrize(("change", "found"), [
    ({}, True),
    ({"released": date(2026, 1, 1)}, False),
    ({"grade": "lower"}, False),
    ({"price": 3}, False),
    ({"price": None}, False),
])
def test_the_auto_check_finds_a_newer_release(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], found: bool,
) -> None:
    new, old = "lab/new", "lab/old"
    route = next(endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.usage_type == "Credits")
    prices = {old: 2, new: change.get("price", 2)}
    routes = {
        model_id: [] if price is None else [replace(
            route, model_id=model_id, price_tiers=(),
            prompt_price_microdollars_per_million_tokens=price,
            completion_price_microdollars_per_million_tokens=price,
        )]
        for model_id, price in prices.items()
    }
    grades = {"higher": [old], "lower": []}
    grades[change.get("grade", "higher")].append(new)
    here = globals()
    monkeypatch.setitem(here, "MODELS", routes)
    monkeypatch.setitem(here, "endpoints_for_model", routes.__getitem__)
    monkeypatch.setitem(here, "GRADE_MEMBERS", grades)
    monkeypatch.setattr(choose_catalog, "_picker_benchmarks", lambda: (
        {}, {old: date(2026, 6, 1), new: change.get("released", date(2026, 12, 1))},
    ))
    assert _replacements(old, [old]) == ([new] if found else [])
    assert _replacements(old, [new, old]) == []
