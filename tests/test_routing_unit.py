"""Unit-level coverage of routing.py — the chat-candidate selection
machinery sits between the request body and the inference runners and
its branches matter for billing correctness (wrong candidate = wrong
provider charged).

The integration tests in test_auth_and_routing exercise the happy
paths through the FastAPI app; these tests pin the edge cases:
provider order/only/ignore/sort/data_collection precedence, fallback
gating, model-id validation."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router.catalog import (
    PRIVACY_TIER_ZERO_RETENTION,
    PROVIDER_JURISDICTION_US,
    endpoint_meets_privacy_requirement,
)
from trusted_router.config import Settings
from trusted_router.routing import (
    _MODEL_PROVIDER_PREFERENCE,
    NO_CURRENT_ROUTES_MESSAGE,
    _sort_endpoint_candidates,
    catalog_endpoint_candidates,
    chat_route_candidates,
    chat_route_endpoint_candidates,
    decide_route_endpoint_candidates,
    embeddings_route_endpoint_candidates,
    provider_route_preferences,
)


def _settings() -> Settings:
    return Settings(environment="test")


@pytest.fixture
def standard_only_model(monkeypatch: pytest.MonkeyPatch) -> str:
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, PROVIDERS
    from trusted_router.catalog_data import Model, ModelEndpoint, Provider

    provider = Provider(slug="unit-standard", name="Standard test provider", supports_prepaid=True)
    model = Model(
        id="unit-standard/chat", name="Standard test model", provider=provider.slug,
        context_length=32768, prepaid_available=True,
    )
    endpoint = ModelEndpoint(
        id="unit-standard/chat:credits", model_id=model.id, provider=provider.slug,
        usage_type="Credits",
    )
    monkeypatch.setitem(PROVIDERS, provider.slug, provider)
    monkeypatch.setitem(MODELS, model.id, model)
    monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)
    return model.id


# ── chat_route_candidates ───────────────────────────────────────────────


def test_chat_route_candidates_explicit_model_yields_one_candidate() -> None:
    candidates = chat_route_candidates(
        {"model": "openai/gpt-5.4-nano"},
        _settings(),
    )
    assert [c.id for c in candidates] == ["openai/gpt-5.4-nano"]


def test_chat_route_candidates_models_array_dedupes_and_preserves_order() -> None:
    candidates = chat_route_candidates(
        {
            "model": "openai/gpt-5.4-nano",
            "models": [
                "openai/gpt-5.4-nano",  # dup with primary, must be dropped
                "mistralai/mistral-small-2603",
                "openai/gpt-5.4-nano",  # second dup
            ],
        },
        _settings(),
    )

    assert [c.id for c in candidates] == [
        "openai/gpt-5.4-nano",
        "mistralai/mistral-small-2603",
    ]


def test_chat_route_candidates_unknown_model_raises_model_not_supported() -> None:
    with pytest.raises(HTTPException) as ctx:
        chat_route_candidates({"model": "skunk/skunkworks"}, _settings())
    assert ctx.value.status_code == 400
    assert ctx.value.detail["error"]["type"] == "model_not_supported"


def test_chat_route_candidates_provider_only_filter_keeps_matching_only() -> None:
    candidates = chat_route_candidates(
        {
            "models": [
                "openai/gpt-5.4-nano",
                "mistralai/mistral-small-2603",
                "anthropic/claude-sonnet-4.6",
            ],
            "provider": {"only": ["mistral", "anthropic"]},
        },
        _settings(),
    )
    assert {c.provider for c in candidates} == {"mistral", "anthropic"}
    assert all(c.provider != "openai" for c in candidates)


def test_chat_route_candidates_provider_ignore_filter_drops_matching() -> None:
    candidates = chat_route_candidates(
        {
            "models": [
                "openai/gpt-5.4-nano",
                "mistralai/mistral-small-2603",
                "anthropic/claude-sonnet-4.6",
            ],
            "provider": {"ignore": ["openai"]},
        },
        _settings(),
    )
    assert all(c.provider != "openai" for c in candidates)
    assert {c.provider for c in candidates} == {"mistral", "anthropic"}


def test_chat_route_candidates_only_and_ignore_combine() -> None:
    """only first, then ignore — ignore takes precedence on overlap."""
    candidates = chat_route_candidates(
        {
            "models": [
                "openai/gpt-5.4-nano",
                "mistralai/mistral-small-2603",
                "anthropic/claude-sonnet-4.6",
            ],
            "provider": {"only": ["openai", "mistral"], "ignore": ["openai"]},
        },
        _settings(),
    )
    assert [c.id for c in candidates] == ["mistralai/mistral-small-2603"]


def test_chat_route_candidates_filter_eliminates_all_raises() -> None:
    with pytest.raises(HTTPException) as ctx:
        chat_route_candidates(
            {
                "models": ["openai/gpt-5.4-nano"],
                "provider": {"only": ["mistral"]},
            },
            _settings(),
        )
    assert ctx.value.status_code == 400
    assert "filters" in ctx.value.detail["error"]["message"].lower()


def test_chat_route_candidates_provider_order_reorders() -> None:
    candidates = chat_route_candidates(
        {
            "models": [
                "openai/gpt-5.4-nano",
                "mistralai/mistral-small-2603",
                "anthropic/claude-sonnet-4.6",
            ],
            "provider": {"order": ["mistral", "anthropic", "openai"]},
        },
        _settings(),
    )
    assert [c.provider for c in candidates] == ["mistral", "anthropic", "openai"]


def test_chat_route_candidates_allow_fallbacks_false_returns_only_head() -> None:
    candidates = chat_route_candidates(
        {
            "model": "mistralai/mistral-small-2603",
            "models": [
                "openai/gpt-5.4-nano",
                "anthropic/claude-sonnet-4.6",
            ],
            "provider": {"allow_fallbacks": False, "order": ["mistral"]},
        },
        _settings(),
    )
    assert len(candidates) == 1
    assert candidates[0].provider == "mistral"


def test_provider_order_is_soft_while_fallbacks_are_enabled() -> None:
    candidates = chat_route_endpoint_candidates(
        {
            "model": "google/gemma-4-31b-it",
            "provider": {"order": ["moonshot"], "allow_fallbacks": True},
        },
        _settings(),
    )

    assert candidates
    assert "kimi" not in {endpoint.provider for _model, endpoint in candidates}
    assert len(candidates) > 1


@pytest.mark.parametrize("provider", [None, {"only": ["google-vertex"]}])
def test_a_model_with_no_route_left_is_not_blamed_on_provider_filters(
    monkeypatch: pytest.MonkeyPatch, provider: dict[str, list[str]] | None,
) -> None:
    """An empty pool such as trustedrouter/free answered "No route candidates
    match the requested provider filters" to a caller who sent none. With no
    route at all, no filter emptied the list. The Go evaluator's
    TestAModelWithNoRouteLeftSaysSo holds it to the same message."""
    model_id = "google/gemma-4-31b-it"
    assert chat_route_endpoint_candidates({"model": model_id}, _settings())
    drop_routes(monkeypatch, model_id)
    body = {"model": model_id, **({"provider": provider} if provider else {})}
    with pytest.raises(HTTPException) as ctx:
        chat_route_endpoint_candidates(body, _settings())

    assert ctx.value.status_code == 400
    assert ctx.value.detail["error"] == {
        "code": 400,
        "message": "The requested model has no routes available right now",
        "type": "model_not_supported",
        "source": "router",
    }


def test_a_decision_model_with_no_route_left_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hosted decide shares the refusal: the Go evaluator answers both with one function."""
    model_id = "typesafe-ai/jev"
    assert decide_route_endpoint_candidates({"model": model_id}, _settings())
    drop_routes(monkeypatch, model_id)
    with pytest.raises(HTTPException) as ctx:
        decide_route_endpoint_candidates({"model": model_id}, _settings())

    assert ctx.value.status_code == 400
    assert ctx.value.detail["error"]["type"] == "model_not_supported"
    assert ctx.value.detail["error"]["message"] == NO_CURRENT_ROUTES_MESSAGE


def test_provider_order_with_fallbacks_disabled_never_escapes_ordered_set() -> None:
    with pytest.raises(HTTPException) as ctx:
        chat_route_endpoint_candidates(
            {
                "model": "google/gemma-4-31b-it",
                "provider": {"order": ["moonshot"], "allow_fallbacks": False},
            },
            _settings(),
        )

    assert ctx.value.status_code == 400
    assert "provider filters" in ctx.value.detail["error"]["message"].lower()


def test_provider_order_with_fallbacks_disabled_selects_first_available_ordered_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import routing
    from trusted_router.catalog_data import ModelEndpoint

    # Test ordering independently of provider retirement dates and live manifests.
    endpoints = [
        ModelEndpoint(
            id=f"unit-gemma@{provider}", model_id="google/gemma-4-31b-it",
            provider=provider, usage_type="Credits",
        )
        for provider in ("cerebras", "together")
    ]
    monkeypatch.setattr(routing, "endpoints_for_model", lambda _model_id: endpoints)
    candidates = chat_route_endpoint_candidates(
        {
            "model": "google/gemma-4-31b-it",
            "provider": {
                "order": ["moonshot", "together", "cerebras"],
                "allow_fallbacks": False,
            },
        },
        _settings(),
    )

    assert len(candidates) == 1
    assert candidates[0][1].provider == "together"


def test_provider_only_remains_hard_with_fallbacks_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "google/gemma-4-31b-it", "tinfoil", author="google-ai-studio"
    )
    candidates = chat_route_endpoint_candidates(
        {
            "model": "google/gemma-4-31b-it",
            "provider": {"only": ["tinfoil"], "allow_fallbacks": True},
        },
        _settings(),
    )

    assert candidates
    assert {endpoint.provider for _model, endpoint in candidates} == {"tinfoil"}


def test_provider_require_parameters_filters_incompatible_endpoints() -> None:
    unfiltered = chat_route_endpoint_candidates(
        {"model": "google/gemma-4-31b-it"},
        _settings(),
    )
    filtered = chat_route_endpoint_candidates(
        {
            "model": "google/gemma-4-31b-it",
            "requested_parameters": ["temperature", "tools"],
            "provider": {"require_parameters": True},
        },
        _settings(),
    )

    assert filtered
    assert len(filtered) < len(unfiltered)
    assert all(
        {"temperature", "tools"}.issubset(endpoint.supported_parameters)
        for _model, endpoint in filtered
    )


def test_provider_max_price_filters_prompt_and_completion_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fixture routes, whatever the hosts charge today: one within both caps,
    # one over the prompt cap and one over the completion cap.
    drop_routes(monkeypatch, "google/gemma-4-31b-it")
    for host, prompt, completion in (
        ("deepinfra", 100_000, 300_000), ("novita", 200_000, 300_000), ("parasail", 100_000, 500_000),
    ):
        serve_on_fixture_route(
            monkeypatch, "google/gemma-4-31b-it", host, author="google-ai-studio",
            prompt_price_microdollars_per_million_tokens=prompt,
            completion_price_microdollars_per_million_tokens=completion,
        )
    candidates = chat_route_endpoint_candidates(
        {
            "model": "google/gemma-4-31b-it",
            "provider": {
                "max_price": {"prompt": "0.15", "completion": "0.40"},
            },
        },
        _settings(),
    )

    assert [endpoint.provider for _model, endpoint in candidates] == ["deepinfra"]
    assert all(
        endpoint.prompt_price_microdollars_per_million_tokens <= 150_000
        and endpoint.completion_price_microdollars_per_million_tokens <= 400_000
        for _model, endpoint in candidates
    )


def _serve_pricey_primary_and_cheap_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_on_fixture_route(
        monkeypatch, "anthropic/claude-opus-4.8", "anthropic", author="anthropic",
        prompt_price_microdollars_per_million_tokens=5_000_000,
        completion_price_microdollars_per_million_tokens=25_000_000,
    )
    serve_on_fixture_route(
        monkeypatch, "google/gemma-4-31b-it", "deepinfra", author="google-ai-studio",
        prompt_price_microdollars_per_million_tokens=100_000,
        completion_price_microdollars_per_million_tokens=400_000,
    )


def test_provider_sort_partition_preserves_or_flattens_model_fallback_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_pricey_primary_and_cheap_fallback(monkeypatch)
    body = {
        "models": ["anthropic/claude-opus-4.8", "google/gemma-4-31b-it"],
        "provider": {"sort": {"by": "price", "partition": "model"}},
    }
    model_partition = chat_route_endpoint_candidates(body, _settings())
    assert model_partition[0][0].id == "anthropic/claude-opus-4.8"

    body["provider"] = {"sort": {"by": "price", "partition": "none"}}
    global_partition = chat_route_endpoint_candidates(body, _settings())
    assert global_partition[0][0].id == "google/gemma-4-31b-it"


def test_provider_order_never_promotes_a_fallback_model_over_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The ordered provider serves only the fallback model.
    _serve_pricey_primary_and_cheap_fallback(monkeypatch)
    candidates = chat_route_endpoint_candidates(
        {
            "models": ["anthropic/claude-opus-4.8", "google/gemma-4-31b-it"],
            "provider": {"order": ["deepinfra"]},
        },
        _settings(),
    )

    assert candidates[0][0].id == "anthropic/claude-opus-4.8"


def test_provider_zdr_true_filters_to_zero_retention_endpoints() -> None:
    candidates = chat_route_endpoint_candidates(
        {
            "model": "google/gemma-4-31b-it",
            "provider": {"zdr": True},
        },
        _settings(),
    )

    assert candidates
    assert all(
        endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_ZERO_RETENTION)
        for _model, endpoint in candidates
    )


def test_unknown_provider_routing_option_fails_closed() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences({"provider": {"future_router_option": True}})

    assert ctx.value.status_code == 400
    assert "future_router_option" in ctx.value.detail["error"]["message"]


def test_disjoint_only_and_no_fallback_order_fail_closed() -> None:
    with pytest.raises(HTTPException) as ctx:
        chat_route_endpoint_candidates(
            {
                "model": "google/gemma-4-31b-it",
                "provider": {
                    "only": ["cerebras"],
                    "order": ["together"],
                    "allow_fallbacks": False,
                },
            },
            _settings(),
        )

    assert ctx.value.status_code == 400
    assert "provider filters" in ctx.value.detail["error"]["message"].lower()


def test_disjoint_alias_and_request_provider_allowlists_fail_closed() -> None:
    with pytest.raises(HTTPException) as ctx:
        chat_route_endpoint_candidates(
            {
                "model": "trustedrouter/eu",
                "provider": {"only": ["deepseek"]},
            },
            _settings(),
        )

    assert ctx.value.status_code == 400
    assert "provider filters" in ctx.value.detail["error"]["message"].lower()


@pytest.mark.parametrize(
    "fallback_control",
    [
        {"allow_fallbacks": False},
        {"provider": {"allow_fallbacks": False}},
    ],
)
def test_allow_fallbacks_false_never_validates_or_routes_fallback_models(
    fallback_control: dict[str, object], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disabled fallback list is inert, including stale model IDs.

    Validating the fallback array before applying the flag can reject a valid
    primary with an error naming a model the caller explicitly disabled.
    """
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    candidates = chat_route_endpoint_candidates(
        {
            "model": "openai/gpt-oss-20b",
            "models": ["google/gemini-2.0-flash-lite"],
            **fallback_control,
        },
        _settings(),
    )

    assert len(candidates) == 1
    model, _endpoint = candidates[0]
    assert model.id == "openai/gpt-oss-20b"


def test_allow_fallbacks_false_uses_first_models_entry_when_model_is_absent() -> None:
    candidates = chat_route_candidates(
        {
            "models": [
                "openai/gpt-5.4-nano",
                "google/gemini-2.0-flash-lite",
            ],
            "allow_fallbacks": False,
        },
        _settings(),
    )

    assert [candidate.id for candidate in candidates] == ["openai/gpt-5.4-nano"]


@pytest.mark.parametrize("rank_order", [
    ("cerebras", "deepseek", "openai", "anthropic"),
    ("anthropic", "openai", "deepseek", "cerebras"),
])
def test_chat_route_candidates_sort_by_throughput_uses_rank_table(
    monkeypatch: pytest.MonkeyPatch, rank_order: tuple[str, ...],
) -> None:
    """sort=throughput orders by the configured throughput-rank map."""
    ranks = {provider: index for index, provider in enumerate(rank_order)}

    def rank(provider, sort):
        assert sort == "throughput"
        return ranks[provider]

    # Hourly production measurements can legitimately reverse the old order.
    monkeypatch.setattr("trusted_router.routing.measured_provider_rank", rank)
    candidates = chat_route_candidates(
        {
            "models": [
                "anthropic/claude-sonnet-4.6",
                "openai/gpt-5.4-nano",
                "meta-llama/llama-3.1-8b-instruct",
                "deepseek/deepseek-v4-flash",
            ],
            "provider": {"sort": "throughput"},
        },
        _settings(),
    )
    assert [c.provider for c in candidates] == list(rank_order)


def test_chat_route_candidates_sort_by_price_orders_cheapest_first() -> None:
    candidates = chat_route_candidates(
        {
            "models": [
                "anthropic/claude-sonnet-4.6",
                "openai/gpt-5.4-nano",
                "deepseek/deepseek-v4-flash",
            ],
            "provider": {"sort": "price"},
        },
        _settings(),
    )
    prices = [
        c.prompt_price_microdollars_per_million_tokens
        + c.completion_price_microdollars_per_million_tokens
        for c in candidates
    ]
    assert prices == sorted(prices), prices


# ── provider_route_preferences ──────────────────────────────────────────


def test_provider_route_preferences_handles_missing_provider_key() -> None:
    prefs = provider_route_preferences({})
    assert prefs.order == ()
    assert prefs.only == frozenset()
    assert prefs.ignore == frozenset()
    assert prefs.allow_fallbacks is True
    assert prefs.sort is None
    assert prefs.data_collection is None


def test_provider_route_preferences_accepts_top_level_allow_fallbacks_alias() -> None:
    prefs = provider_route_preferences({"allow_fallbacks": False})
    assert prefs.allow_fallbacks is False


def test_top_level_no_fallbacks_pins_exact_request_to_one_provider_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(monkeypatch, "openai/gpt-oss-20b", "deepinfra", author="openai")
    candidates = chat_route_endpoint_candidates(
        {
            "model": "openai/gpt-oss-20b",
            "allow_fallbacks": False,
        },
        _settings(),
    )

    assert len(candidates) == 1
    assert candidates[0][0].id == "openai/gpt-oss-20b"


def test_provider_route_preferences_rejects_conflicting_fallback_controls() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences(
            {
                "allow_fallbacks": False,
                "provider": {"allow_fallbacks": True},
            }
        )
    assert ctx.value.status_code == 400
    assert "conflict" in ctx.value.detail["error"]["message"].lower()


def test_provider_route_preferences_rejects_non_boolean_top_level_fallback_control() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences({"allow_fallbacks": "false"})
    assert ctx.value.status_code == 400
    assert ctx.value.detail["error"]["message"] == "allow_fallbacks must be a boolean"


def test_provider_route_preferences_handles_provider_as_non_dict() -> None:
    """An SDK that sends `provider: "openai"` (string instead of dict)
    must not crash — we treat it as no preferences."""
    prefs = provider_route_preferences({"provider": "openai"})
    assert prefs.order == ()
    assert prefs.allow_fallbacks is True


def test_provider_route_preferences_normalizes_provider_aliases() -> None:
    """`google-ai-studio`, `mistralai`, `moonshot` all resolve to
    canonical provider slugs so client-side aliases land in the same
    filter buckets as the canonical forms."""
    prefs = provider_route_preferences(
        {
            "provider": {
                "only": [
                    "google-ai-studio",
                    "google-vertex",
                    "vertex-ai",
                    "mistralai",
                    "moonshot",
                ]
            }
        }
    )
    assert prefs.only == frozenset(
        {"google-ai-studio", "google-vertex", "mistral", "kimi"}
    )


@pytest.mark.parametrize("legacy", ["gemini", "google"])
def test_provider_route_preferences_expands_legacy_google_group(legacy: str) -> None:
    prefs = provider_route_preferences(
        {"provider": {"order": [legacy], "only": [legacy], "ignore": [legacy]}}
    )
    expected = ("google-vertex", "google-ai-studio")
    assert prefs.order == expected
    assert prefs.only == frozenset(expected)
    assert prefs.ignore == frozenset(expected)


def test_provider_route_preferences_accepts_comma_separated_order() -> None:
    prefs = provider_route_preferences({"provider": {"order": "anthropic, openai"}})
    assert prefs.order == ("anthropic", "openai")


@pytest.mark.parametrize("value", ["us", "US", "usa", "united-states", "united states"])
def test_provider_route_preferences_accepts_us_jurisdiction_aliases(value: str) -> None:
    prefs = provider_route_preferences({"provider": {"jurisdiction": value}})
    assert prefs.provider_jurisdiction == PROVIDER_JURISDICTION_US


def test_provider_route_preferences_rejects_non_us_jurisdiction() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences({"provider": {"jurisdiction": "eu"}})
    assert ctx.value.status_code == 400
    assert "supports only 'us'" in ctx.value.detail["error"]["message"]


def test_provider_route_preferences_rejects_router_as_provider() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences({"provider": {"only": ["openrouter"]}})
    assert ctx.value.status_code == 400
    assert ctx.value.detail["error"]["message"] == (
        "Routing filters cannot contain router name 'openrouter'. "
        "Use model='trustedrouter/zdr' or another TrustedRouter alias, "
        "and omit the router from provider filters."
    )


def test_provider_route_preferences_rejects_unknown_provider_filter() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences({"provider": {"only": ["not-a-provider"]}})
    assert ctx.value.status_code == 400
    assert "Unknown provider" in ctx.value.detail["error"]["message"]


def test_provider_route_preferences_rejects_non_boolean_allow_fallbacks() -> None:
    with pytest.raises(HTTPException) as ctx:
        provider_route_preferences({"provider": {"allow_fallbacks": "yes"}})
    assert ctx.value.status_code == 400
    assert ctx.value.detail["error"]["type"] == "bad_request"


def test_provider_route_preferences_data_collection_validates_enum() -> None:
    allowed = provider_route_preferences({"provider": {"data_collection": "deny"}})
    assert allowed.data_collection == "deny"

    with pytest.raises(HTTPException):
        provider_route_preferences({"provider": {"data_collection": "maybe"}})


def test_provider_route_preferences_rejects_unknown_sort_mode() -> None:
    with pytest.raises(HTTPException):
        provider_route_preferences({"provider": {"sort": "popularity"}})


# ── provider.min_privacy (privacy-tier routing) ─────────────────────────


def test_min_privacy_parses_friendly_aliases() -> None:
    from trusted_router.catalog import (
        PRIVACY_TIER_CONFIDENTIAL,
        PRIVACY_TIER_ZERO_RETENTION,
    )

    p = provider_route_preferences({"model": "x", "provider": {"min_privacy": "zdr"}})
    assert p.min_privacy_rank == PRIVACY_TIER_ZERO_RETENTION
    p2 = provider_route_preferences({"model": "x", "provider": {"min_privacy": "maximum"}})
    assert p2.min_privacy_rank == PRIVACY_TIER_CONFIDENTIAL
    for alias in ("e2e", "e2ee"):
        preferences = provider_route_preferences(
            {"model": "x", "provider": {"min_privacy": alias}}
        )
        assert preferences.min_privacy_rank == PRIVACY_TIER_CONFIDENTIAL
    # Default: no filter.
    assert provider_route_preferences({"model": "x"}).min_privacy_rank == 0


def test_confidential_privacy_tier_requires_compute_e2ee_and_zdr() -> None:
    from trusted_router.catalog import (
        PRIVACY_TIER_CONFIDENTIAL,
        PRIVACY_TIER_STANDARD,
        Provider,
        provider_privacy_tier,
    )

    confidential_compute_only = Provider(
        slug="compute-only",
        name="Compute only",
        provider_confidential_compute=True,
        provider_e2ee=False,
    )
    e2ee_only = Provider(
        slug="e2ee-only",
        name="E2EE only",
        provider_confidential_compute=False,
        provider_e2ee=True,
    )
    both = Provider(
        slug="both",
        name="Both",
        provider_confidential_compute=True,
        provider_e2ee=True,
    )
    all_three = Provider(
        slug="all-three",
        name="All three",
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_zero_data_retention=True,
    )

    assert provider_privacy_tier(confidential_compute_only) == PRIVACY_TIER_STANDARD
    assert provider_privacy_tier(e2ee_only) == PRIVACY_TIER_STANDARD
    assert provider_privacy_tier(both) == PRIVACY_TIER_STANDARD
    assert provider_privacy_tier(all_three) == PRIVACY_TIER_CONFIDENTIAL


def test_min_privacy_rejects_unknown_value() -> None:
    with pytest.raises(HTTPException) as exc:
        provider_route_preferences({"model": "x", "provider": {"min_privacy": "kinda-private"}})
    assert exc.value.status_code == 400


def test_min_privacy_zdr_on_auto_keeps_only_zdr_reachable() -> None:
    from trusted_router.catalog import (
        PRIVACY_TIER_ZERO_RETENTION,
        model_max_privacy_tier,
    )

    candidates = chat_route_candidates(
        {"model": "trustedrouter/auto", "provider": {"min_privacy": "zdr"}},
        _settings(),
    )
    assert candidates, "expected ZDR-reachable candidates in the Auto pool"
    for model in candidates:
        assert model_max_privacy_tier(model) >= PRIVACY_TIER_ZERO_RETENTION


def test_min_privacy_confidential_keeps_confidential_reachable_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.catalog import (
        PRIVACY_TIER_CONFIDENTIAL,
        endpoint_privacy_tier,
        model_max_privacy_tier,
    )

    # GLM 5.2 with one confidential route must still route.
    route = serve_on_fixture_route(monkeypatch, "z-ai/glm-5.2", "chutes", author="zai")
    assert endpoint_privacy_tier(route) >= PRIVACY_TIER_CONFIDENTIAL, "fixture"
    candidates = chat_route_candidates(
        {"model": "z-ai/glm-5.2", "provider": {"min_privacy": "confidential"}},
        _settings(),
    )
    assert candidates
    assert all(model_max_privacy_tier(m) >= PRIVACY_TIER_CONFIDENTIAL for m in candidates)


def test_min_privacy_confidential_never_routes_to_the_model_vendor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    from trusted_router.catalog import PROVIDERS

    # Z.AI's own API and a third-party host both carry every Confidential flag.
    for slug in ("zai", "chutes"):
        monkeypatch.setitem(
            PROVIDERS,
            slug,
            dataclasses.replace(
                PROVIDERS[slug],
                provider_confidential_compute=True,
                provider_e2ee=True,
                provider_zero_data_retention=True,
            ),
        )
    drop_routes(monkeypatch, "z-ai/glm-5.2")
    serve_on_fixture_route(monkeypatch, "z-ai/glm-5.2", "zai", author="zai")
    serve_on_fixture_route(monkeypatch, "z-ai/glm-5.2", "chutes", author="zai")

    def hosts(provider: dict[str, object]) -> set[str]:
        body = {"model": "z-ai/glm-5.2", "provider": provider}
        return {endpoint.provider for _model, endpoint in chat_route_endpoint_candidates(body, _settings())}

    assert hosts({}) == {"zai", "chutes"}
    assert hosts({"min_privacy": "confidential"}) == {"chutes"}
    # Without a third-party Confidential host, the request fails closed.
    drop_routes(monkeypatch, "z-ai/glm-5.2")
    serve_on_fixture_route(monkeypatch, "z-ai/glm-5.2", "zai", author="zai")
    with pytest.raises(HTTPException) as exc:
        hosts({"min_privacy": "confidential"})
    assert exc.value.status_code == 400


def test_min_privacy_too_high_for_model_raises() -> None:
    # A no-store-only model demanded at confidential tier has no route —
    # fail closed rather than silently downgrade.
    with pytest.raises(HTTPException) as exc:
        chat_route_candidates(
            {"model": "openai/gpt-5.4-nano", "provider": {"min_privacy": "confidential"}},
            _settings(),
        )
    assert exc.value.status_code == 400


def test_model_shape_exposes_privacy_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.catalog import MODELS, endpoint_privacy_tier, model_to_openrouter_shape

    # A model served by a zero-retention+ route exposes the tier label and
    # >= ZDR. (anthropic/openai/google were downgraded from ZDR to standard in
    # 4faa10d, so they no longer clear tier 2.)
    route = serve_on_fixture_route(
        monkeypatch, "deepseek/deepseek-v3.2", "chutes", author="deepseek"
    )
    assert endpoint_privacy_tier(route) >= PRIVACY_TIER_ZERO_RETENTION, "fixture"
    zdr_model = MODELS["deepseek/deepseek-v3.2"]
    shape = model_to_openrouter_shape(zdr_model)
    tr = shape["trustedrouter"]
    assert "privacy_tier" in tr
    assert "privacy_tier_label" in tr
    assert tr["privacy_tier"] >= 2  # zero retention or better


def test_data_collection_deny_soft_fallback_keeps_standard_only_model_and_endpoints(
    standard_only_model: str,
) -> None:
    from trusted_router.catalog import (
        MODELS,
        PRIVACY_TIER_NO_STORE,
        endpoint_privacy_tier,
        endpoints_for_model,
        model_max_privacy_tier,
    )

    model_id = standard_only_model
    catalog_endpoints = endpoints_for_model(model_id)
    assert model_max_privacy_tier(MODELS[model_id]) < PRIVACY_TIER_NO_STORE
    assert all(endpoint_privacy_tier(endpoint) < PRIVACY_TIER_NO_STORE for endpoint in catalog_endpoints)

    body = {"model": model_id, "provider": {"data_collection": "deny"}}
    candidates = chat_route_candidates(body, _settings())
    endpoint_candidates = chat_route_endpoint_candidates(body, _settings())

    assert [model.id for model in candidates] == [model_id]
    assert {endpoint.id for _model, endpoint in endpoint_candidates} == {
        endpoint.id for endpoint in catalog_endpoints
    }


def test_data_collection_deny_still_filters_when_satisfiable(
    standard_only_model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.catalog import (
        PRIVACY_TIER_NO_STORE,
        endpoint_privacy_tier,
        endpoints_for_model,
        model_max_privacy_tier,
    )

    standard_model_id = standard_only_model
    private_model_id = "deepseek/deepseek-v3.2"
    # One no-store route and one standard route, as fixtures: which hosts
    # serve the model today is provider state.
    drop_routes(monkeypatch, private_model_id)
    no_store = serve_on_fixture_route(monkeypatch, private_model_id, "deepinfra", author="deepseek")
    standard = serve_on_fixture_route(monkeypatch, private_model_id, "novita", author="deepseek")
    assert endpoint_privacy_tier(standard) < PRIVACY_TIER_NO_STORE <= endpoint_privacy_tier(
        no_store
    ), "fixture"
    candidates = chat_route_candidates(
        {
            "models": [standard_model_id, private_model_id],
            "provider": {"data_collection": "deny"},
        },
        _settings(),
    )
    assert [model.id for model in candidates] == [private_model_id]
    assert all(model_max_privacy_tier(model) >= PRIVACY_TIER_NO_STORE for model in candidates)

    endpoint_candidates = chat_route_endpoint_candidates(
        {"model": private_model_id, "provider": {"data_collection": "deny"}},
        _settings(),
    )
    assert endpoint_candidates
    assert any(
        endpoint_privacy_tier(endpoint) < PRIVACY_TIER_NO_STORE
        for endpoint in endpoints_for_model(private_model_id)
    )
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_NO_STORE
        for _model, endpoint in endpoint_candidates
    )


def test_embeddings_data_collection_deny_soft_fallback_keeps_standard_model_endpoints() -> None:
    from trusted_router.catalog import (
        PRIVACY_TIER_NO_STORE,
        endpoint_privacy_tier,
        endpoints_for_model,
    )

    model_id = "google/gemini-embedding-001"
    catalog_endpoints = endpoints_for_model(model_id)
    assert catalog_endpoints
    assert all(endpoint_privacy_tier(endpoint) < PRIVACY_TIER_NO_STORE for endpoint in catalog_endpoints)

    candidates_without_deny = embeddings_route_endpoint_candidates({"model": model_id}, _settings())
    candidates_with_deny = embeddings_route_endpoint_candidates(
        {"model": model_id, "provider": {"data_collection": "deny"}},
        _settings(),
    )

    assert [endpoint.id for _model, endpoint in candidates_with_deny] == [
        endpoint.id for _model, endpoint in candidates_without_deny
    ]


def test_embeddings_provider_only_stays_hard_when_data_collection_soft_falls_back() -> None:
    with pytest.raises(HTTPException) as exc:
        embeddings_route_endpoint_candidates(
            {
                "model": "openai/text-embedding-3-large",
                "provider": {"only": ["cohere"], "data_collection": "deny"},
            },
            _settings(),
        )
    assert exc.value.status_code == 400
    assert "filters" in exc.value.detail["error"]["message"].lower()


def test_catalog_data_collection_deny_soft_fallback_and_satisfiable_filtering() -> None:
    from trusted_router.catalog import (
        MODELS,
        PRIVACY_TIER_NO_STORE,
        endpoint_privacy_tier,
        endpoints_for_model,
    )

    standard_model_id = "google/gemini-embedding-001"
    standard_endpoints = endpoints_for_model(standard_model_id)
    assert standard_endpoints
    assert all(
        endpoint_privacy_tier(endpoint) < PRIVACY_TIER_NO_STORE for endpoint in standard_endpoints
    )

    deny_prefs = provider_route_preferences({"provider": {"data_collection": "deny"}})
    standard_candidates = catalog_endpoint_candidates(MODELS[standard_model_id], deny_prefs)
    assert {endpoint.id for _model, endpoint in standard_candidates} == {
        endpoint.id for endpoint in standard_endpoints
    }

    mixed_model_id = None
    mixed_endpoints = []
    mixed_qualifying_endpoints = []
    for model_id in MODELS:
        endpoints = endpoints_for_model(model_id)
        qualifying_endpoints = [
            endpoint
            for endpoint in endpoints
            if endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_NO_STORE
        ]
        if qualifying_endpoints and len(qualifying_endpoints) < len(endpoints):
            mixed_model_id = model_id
            mixed_endpoints = endpoints
            mixed_qualifying_endpoints = qualifying_endpoints
            break

    assert mixed_model_id is not None
    mixed_candidates = catalog_endpoint_candidates(MODELS[mixed_model_id], deny_prefs)
    mixed_candidate_ids = {endpoint.id for _model, endpoint in mixed_candidates}
    mixed_endpoint_ids = {endpoint.id for endpoint in mixed_endpoints}
    mixed_qualifying_endpoint_ids = {endpoint.id for endpoint in mixed_qualifying_endpoints}

    assert mixed_candidate_ids == mixed_qualifying_endpoint_ids
    assert mixed_candidate_ids
    assert mixed_candidate_ids < mixed_endpoint_ids


def test_provider_only_stays_hard_when_data_collection_soft_falls_back() -> None:
    with pytest.raises(HTTPException) as exc:
        chat_route_candidates(
            {
                "model": "mistralai/mistral-small-2603",
                "provider": {"only": ["openai"], "data_collection": "deny"},
            },
            _settings(),
        )
    assert exc.value.status_code == 400
    assert "filters" in exc.value.detail["error"]["message"].lower()


def test_min_privacy_stays_hard_when_data_collection_soft_falls_back(standard_only_model: str) -> None:
    with pytest.raises(HTTPException) as exc:
        chat_route_candidates(
            {
                "model": standard_only_model,
                "provider": {"data_collection": "deny", "min_privacy": "no_store"},
            },
            _settings(),
        )
    assert exc.value.status_code == 400
    assert "filters" in exc.value.detail["error"]["message"].lower()


def test_unverified_provider_defaults_to_stores_content() -> None:
    # Conservative default: a provider with no explicit posture is assumed
    # to store content (tier STANDARD), never silently "no-store".
    from trusted_router.catalog import PRIVACY_TIER_STANDARD, PROVIDERS, provider_privacy_tier

    assert provider_privacy_tier(PROVIDERS["mistral"]) == PRIVACY_TIER_STANDARD
    assert PROVIDERS["mistral"].stores_content is True


# ── reliability-informed endpoint preference (Phase 4) ──────────────────


def _credits_endpoint(provider: str):
    """A prepaid (Credits) route on a provider. Reliability preference belongs
    to the provider, not to whichever models it lists today."""
    from trusted_router.catalog_data import Model, ModelEndpoint

    model = Model(id="unit/preference-model", name="Preference", provider=provider,
                  context_length=32768, prepaid_available=True)
    return model, ModelEndpoint(
        id=f"{model.id}@{provider}/prepaid", model_id=model.id, provider=provider,
        usage_type="Credits",
    )


def test_default_endpoint_routing_prefers_reliable_host_over_flaky(monkeypatch) -> None:
    monkeypatch.setattr(
        "trusted_router.routing.measured_provider_rank",
        lambda provider, sort: 0 if provider == "deepinfra" else 2000,
    )
    flaky = _credits_endpoint("parasail")
    reliable = _credits_endpoint("deepinfra")
    # Sorting providers is model-local. Reuse one model to isolate provider
    # preference from the separate model fallback order contract.
    ordered = _sort_endpoint_candidates(
        [(flaky[0], flaky[1]), (flaky[0], reliable[1])],
        provider_route_preferences({}),
    )
    assert [ep.provider for _, ep in ordered] == ["deepinfra", "parasail"]


def test_explicit_provider_order_overrides_reliability_preference() -> None:
    flaky = _credits_endpoint("parasail")
    reliable = _credits_endpoint("deepinfra")
    prefs = provider_route_preferences({"provider": {"order": ["parasail"]}})
    ordered = _sort_endpoint_candidates(
        [(flaky[0], flaky[1]), (flaky[0], reliable[1])],
        prefs,
    )
    assert ordered[0][1].provider == "parasail"  # caller's explicit order wins


def _serve_glm_52_on_fixture_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    drop_routes(monkeypatch, "z-ai/glm-5.2")
    for host, prompt in (("baseten", 900_000), ("parasail", 1_000_000), ("zai", 800_000)):
        serve_on_fixture_route(
            monkeypatch, "z-ai/glm-5.2", host, author="zai",
            prompt_price_microdollars_per_million_tokens=prompt,
        )


def test_glm_52_defaults_to_parasail_without_funded_host_with_fallbacks_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_glm_52_on_fixture_routes(monkeypatch)
    candidates = chat_route_endpoint_candidates(
        {"model": "z-ai/glm-5.2", "provider": {"usage": "credits"}},
        _settings(),
    )

    assert candidates[0][1].provider == "parasail"
    assert len(candidates) > 1


def test_glm_52_explicit_provider_preferences_override_parasail_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_glm_52_on_fixture_routes(monkeypatch)
    ordered = chat_route_endpoint_candidates(
        {
            "model": "z-ai/glm-5.2",
            "provider": {"usage": "credits", "order": ["baseten"]},
        },
        _settings(),
    )
    price_sorted = chat_route_endpoint_candidates(
        {
            "model": "z-ai/glm-5.2",
            "provider": {"usage": "credits", "sort": "price"},
        },
        _settings(),
    )

    assert ordered[0][1].provider == "baseten"
    assert (
        price_sorted[0][1].prompt_price_microdollars_per_million_tokens
        + price_sorted[0][1].completion_price_microdollars_per_million_tokens
    ) == min(
        endpoint.prompt_price_microdollars_per_million_tokens
        + endpoint.completion_price_microdollars_per_million_tokens
        for _model, endpoint in price_sorted
    )


def test_glm_52_provider_preference_does_not_override_primary_model_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requested alone, GLM 5.2 prefers its Parasail route to every other host,
    # and the primary model rides Novita, which ranks low by default: fixture
    # routes both, whoever lists these models today.
    for model_id, host, author in (
        ("deepseek/deepseek-v4-flash-0731", "novita", "deepseek"),
        ("z-ai/glm-5.2", "parasail", "zai"),
    ):
        drop_routes(monkeypatch, model_id)
        serve_on_fixture_route(monkeypatch, model_id, host, author=author)
    candidates = chat_route_endpoint_candidates(
        {
            "model": "deepseek/deepseek-v4-flash-0731",
            "models": ["z-ai/glm-5.2"],
            "provider": {"usage": "credits"},
        },
        _settings(),
    )

    assert candidates[0][0].id == "deepseek/deepseek-v4-flash-0731"
    assert [endpoint.id for _model, endpoint in candidates] == [
        "deepseek/deepseek-v4-flash-0731@novita/prepaid",
        "z-ai/glm-5.2@parasail/prepaid",
    ]


@pytest.mark.parametrize("alias", ["trustedrouter/confidential", "trustedrouter/verified"])
def test_confidential_alias_uses_exact_e2e_endpoint_pool(alias: str) -> None:
    confidential = chat_route_endpoint_candidates(
        {"model": alias},
        _settings(),
    )
    e2e = chat_route_endpoint_candidates(
        {"model": "trustedrouter/e2e"},
        _settings(),
    )

    assert [endpoint.id for _model, endpoint in confidential] == [
        endpoint.id for _model, endpoint in e2e
    ]


@pytest.mark.parametrize(
    ("model_id", "failing_provider"),
    [
        ("deepseek/deepseek-v4.1-flash", "nvidia-nim"),
        ("qwen/qwen3.5-397b-a17b", "chutes"),
    ],
)
def test_provider_incident_preference_preserves_model_and_explicit_pins(
    monkeypatch: pytest.MonkeyPatch, model_id: str, failing_provider: str,
) -> None:
    # The incident preference puts the failing host last, not the hosts' live
    # health: provider_routing_evidence.json is rewritten by the hourly price
    # refresh, and with no preference for a model the default order follows it.
    monkeypatch.setitem(_MODEL_PROVIDER_PREFERENCE, model_id, {failing_provider: 3_000})
    # Rank the failing host best on measured health, so only the preference can
    # put it last: with live evidence that already ranks it low, a routing that
    # ignored the preference would still pass.
    monkeypatch.setattr(
        "trusted_router.routing.measured_provider_rank",
        lambda provider, sort: 0 if provider == failing_provider else 2_000,
    )
    drop_routes(monkeypatch, model_id)
    for provider in (failing_provider, "novita"):
        serve_on_fixture_route(monkeypatch, model_id, provider, author=model_id.split("/")[0])

    def routes(provider: dict) -> list:
        return chat_route_endpoint_candidates(
            {"model": model_id, "provider": {"usage": "credits", **provider}}, _settings(),
        )

    default = routes({})
    assert [endpoint.provider for _, endpoint in default] == ["novita", failing_provider]
    assert {model.id for model, _ in default} == {model_id}
    assert {endpoint.provider for _, endpoint in default} == {"novita", failing_provider}
    pinned = routes({"only": [failing_provider], "allow_fallbacks": False})
    assert len(pinned) == 1 and pinned[0][1].provider == failing_provider
    assert routes({"order": [failing_provider]})[0][1].provider == failing_provider
    assert routes({"sort": "price"})[0][1].provider == failing_provider
    if failing_provider == "chutes":
        confidential = routes({"min_privacy": "confidential"})
        assert [endpoint.provider for _, endpoint in confidential] == ["chutes"]


def test_same_preference_tier_keeps_catalog_order(monkeypatch) -> None:
    monkeypatch.setattr("trusted_router.routing.measured_provider_rank", lambda provider, sort: 0)
    monkeypatch.setattr("trusted_router.routing.endpoint_meets_privacy_requirement", lambda *args: True)
    a = _credits_endpoint("deepinfra")
    b = _credits_endpoint("cerebras")
    ordered = _sort_endpoint_candidates([a, b], provider_route_preferences({}))
    assert [ep.provider for _, ep in ordered] == ["deepinfra", "cerebras"]


# ── OpenAI bare/dated model-id aliasing ─────────────────────────────────
# LiteLLM / the OpenAI SDK send the bare name (`gpt-4.1`) or OpenAI's dated
# snapshot (`gpt-4.1-2025-04-14`); the catalog ids are vendor-prefixed. These
# must resolve to the canonical id so standard OpenAI tooling works shim-free.


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("gpt-4.1", "openai/gpt-4.1"),
        ("gpt-4.1-2025-04-15", "openai/gpt-4.1"),  # unlisted date falls back to family
        ("gpt-4.1-mini", "openai/gpt-4.1-mini"),
        ("gpt-4.1-mini-2025-04-15", "openai/gpt-4.1-mini"),
        ("openai/gpt-4.1", "openai/gpt-4.1"),  # canonical id unchanged
    ],
)
def test_chat_route_candidates_resolves_openai_aliases(
    requested: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An alias resolves to a model the catalog carries; carry it on a fixture
    # route, whether or not OpenAI lists it today.
    serve_on_fixture_route(monkeypatch, expected, "openai", author="openai")
    candidates = chat_route_candidates({"model": requested}, _settings())
    assert [c.id for c in candidates] == [expected]


@pytest.mark.parametrize("family", ["gpt-4.1", "gpt-4.1-mini"])
def test_listed_snapshot_takes_precedence_over_family(family, monkeypatch) -> None:
    from dataclasses import replace

    from trusted_router.catalog import MODELS
    from trusted_router.routing import resolve_model_alias

    native = f"{family}-2025-04-14"
    public = f"openai/{native}"
    serve_on_fixture_route(monkeypatch, f"openai/{family}", "openai", author="openai")
    # Exercise alias resolution independently of today's snapshot availability.
    monkeypatch.setitem(MODELS, public, replace(MODELS[f"openai/{family}"], id=public))
    assert resolve_model_alias(native) == public
    assert resolve_model_alias(public) == public


def test_chat_route_candidates_unknown_model_still_rejected() -> None:
    # The aliaser is conservative: an id that resolves to nothing in the catalog
    # must still surface MODEL_NOT_SUPPORTED, not get silently rewritten.
    with pytest.raises(HTTPException):
        chat_route_candidates({"model": "gpt-9.9-imaginary-2099-01-01"}, _settings())


def test_resolve_model_alias_is_a_noop_for_canonical_and_meta_ids() -> None:
    from trusted_router.routing import resolve_model_alias

    assert resolve_model_alias("openai/gpt-4.1") == "openai/gpt-4.1"
    assert resolve_model_alias("trustedrouter/auto") == "trustedrouter/auto"
    assert resolve_model_alias("totally-unknown") == "totally-unknown"
