"""Which models `trustedrouter/auto`, `/cheap` and `/fast` choose, and in what order."""

from __future__ import annotations

from dataclasses import replace

import pytest

from trusted_router import choose_catalog, routing_candidates
from trusted_router.catalog import MODELS, endpoint_privacy_tier, model_to_openrouter_shape
from trusted_router.catalog_data import (
    CHEAP_MODEL_ID,
    DEFAULT_AUTO_MODEL_ORDER,
    GRADE_MEMBERS,
    PRIVACY_TIER_ZERO_RETENTION,
    Model,
)
from trusted_router.config import Settings
from trusted_router.routing import chat_route_endpoint_candidates
from trusted_router.routing_candidates import FAST_MODEL_ORDER, cheap_candidate_models

GRADED = {member for grade in GRADE_MEMBERS.values() for member in grade}


def _price(model: Model) -> int:
    return (
        model.prompt_price_microdollars_per_million_tokens
        + model.completion_price_microdollars_per_million_tokens
    )


# --- cheap --------------------------------------------------------------------


@pytest.mark.catalog_as_built
def test_cheap_is_each_labs_cheapest_graded_model_by_price() -> None:
    pool = cheap_candidate_models()
    ids = [model.id for model in pool]
    assert len(ids) == 8
    assert set(ids) <= GRADED
    labs = [model_id.split("/", 1)[0] for model_id in ids]
    assert len(set(labs)) == len(labs), "one provider's trouble must not empty the pool"
    prices = [_price(model) for model in pool]
    assert prices == sorted(prices)
    assert prices[0] > 0
    # The alias advertises one window, whichever member answers.
    assert min(model.context_length for model in pool) >= MODELS[CHEAP_MODEL_ID].context_length
    advertised = model_to_openrouter_shape(MODELS[CHEAP_MODEL_ID])
    assert advertised["trustedrouter"]["auto_candidates"] == ids


@pytest.mark.parametrize("limit", [0, 1, 2, 4, 8])
def test_cheap_limit_keeps_the_cheapest(limit: int) -> None:
    assert cheap_candidate_models(limit=limit) == cheap_candidate_models()[:limit]


@pytest.mark.parametrize(
    ("graded", "changes", "joins"),
    [
        (True, {}, True),
        # A free preview, a tiny old model or one for a single task costs least
        # too. Nobody grades it.
        (False, {}, False),
        (True, {"prompt_price_microdollars_per_million_tokens": 0,
                "completion_price_microdollars_per_million_tokens": 0}, False),
        (True, {"context_length": 8_000}, False),
    ],
)
def test_cheap_takes_only_a_graded_paid_model_with_the_window(
    monkeypatch: pytest.MonkeyPatch, graded: bool, changes: dict[str, int], joins: bool,
) -> None:
    newcomer = replace(
        cheap_candidate_models()[0], id="newlab/tiny",
        **{"prompt_price_microdollars_per_million_tokens": 1,
           "completion_price_microdollars_per_million_tokens": 1, **changes},
    )
    monkeypatch.setitem(MODELS, newcomer.id, newcomer)
    if graded:
        monkeypatch.setattr(
            routing_candidates, "GRADE_MEMBERS", {**GRADE_MEMBERS, "test": (newcomer.id,)}
        )
    ids = [model.id for model in cheap_candidate_models()]
    assert (ids[0] == newcomer.id) is joins
    assert (newcomer.id in ids) is joins


def test_cheap_moves_on_when_a_member_leaves_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    before = [model.id for model in cheap_candidate_models()]
    monkeypatch.delitem(MODELS, before[0])
    after = [model.id for model in cheap_candidate_models()]
    assert before[0] not in after
    assert len(after) == 8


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


@pytest.mark.provider_health
def test_no_dear_route_sets_the_hold_of_every_auto_request() -> None:
    """Live prices: at most $5 per million output tokens, so that 4,096 tokens
    hold two cents and not nine."""
    dear = {
        endpoint.id: endpoint.completion_price_microdollars_per_million_tokens
        for _model, endpoint in chat_route_endpoint_candidates(
            {"model": "trustedrouter/auto", "messages": []}, Settings()
        )
        if endpoint.completion_price_microdollars_per_million_tokens > 5_000_000
    }
    assert not dear


def _replacements(member: str) -> list[str]:
    """Models of the member's lab that came out later, in the same grade or a
    better one, for no more money, and are not ahead of it in the ladder."""
    _scores, released = choose_catalog._picker_benchmarks()
    grade = {model_id: rank for rank, ids in enumerate(GRADE_MEMBERS.values()) for model_id in ids}
    ahead = DEFAULT_AUTO_MODEL_ORDER[: DEFAULT_AUTO_MODEL_ORDER.index(member)]
    return [
        other for other in grade
        if other.split("/", 1)[0] == member.split("/", 1)[0]
        and other not in ahead and other in MODELS and member in MODELS
        and released.get(other) is not None and released.get(member) is not None
        and released[other] > released[member]
        and grade[other] <= grade.get(member, len(GRADE_MEMBERS))
        and _price(MODELS[other]) <= _price(MODELS[member])
    ]


@pytest.mark.provider_health
def test_no_lab_has_released_a_better_auto_model() -> None:
    """The ladder is chosen by hand. The day's index and prices say when it is
    out of date; provider-catalog-health.yml reports it hourly."""
    stale = {member: found for member in DEFAULT_AUTO_MODEL_ORDER if (found := _replacements(member))}
    assert not stale, f"auto should move to a newer release: {stale}"


def test_the_auto_check_finds_a_newer_release(monkeypatch: pytest.MonkeyPatch) -> None:
    new, old = "deepseek/deepseek-v4.1-flash-1214", "deepseek/deepseek-v4.1-flash-1017"
    for model_id in (new, old):
        base = MODELS.get(model_id) or next(iter(cheap_candidate_models()))
        monkeypatch.setitem(MODELS, model_id, replace(
            base, id=model_id, prompt_price_microdollars_per_million_tokens=2,
            completion_price_microdollars_per_million_tokens=2,
        ))
    monkeypatch.setitem(GRADE_MEMBERS, "trustedrouter/professional", (old, new))
    monkeypatch.setitem(globals(), "DEFAULT_AUTO_MODEL_ORDER", [new, old])
    assert _replacements(old) == []
    monkeypatch.setitem(globals(), "DEFAULT_AUTO_MODEL_ORDER", [old])
    assert _replacements(old) == [new]
