"""An upstream provider's out-of-funds 402 on a TrustedRouter-funded route.

Incident 2026-11-18: TrustedRouter's Venice account ran dry and Venice-only
models answered customers with Venice's own "add credits" 402 for hours. The
account is TrustedRouter's, so its prepaid routes leave the front of rotation
on the first funding failure and return on the next served request.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.test_gateway_fallback_billing import _client_and_key
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.routing_state import PROVIDER_FUNDING_HOLD_SECONDS, RoutingState
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.storage import STORE
from trusted_router.types import UsageType

_MODEL = "venice/funding-hold-fixture"
_VENICE_ONLY = "venice/venice-only-fixture"


def _endpoint(provider: str, usage_type: str = "Credits") -> ModelEndpoint:
    suffix = "byok" if usage_type == "BYOK" else "prepaid"
    return ModelEndpoint(
        id=f"{_MODEL}@{provider}/{suffix}", model_id=_MODEL, provider=provider,
        usage_type=usage_type,
    )


def _model() -> Model:
    return Model(id=_MODEL, name=_MODEL, provider="fixture", context_length=8192)


# Unit: the routing hold itself.


def test_funding_hold_demotes_only_the_held_providers_prepaid_routes() -> None:
    state = RoutingState()
    venice, venice_byok, other = (
        _endpoint("venice"), _endpoint("venice", "BYOK"), _endpoint("together"),
    )
    candidates = [(_model(), venice), (_model(), venice_byok), (_model(), other)]

    assert state.demote_funding_held(candidates, now=0.0) == candidates
    state.hold_provider_funding("venice", now=0.0)

    demoted = state.demote_funding_held(candidates, now=1.0)
    # BYOK runs on the customer's own Venice account and keeps its place; the
    # held prepaid route is kept as the last resort, never dropped.
    assert [endpoint for _, endpoint in demoted] == [venice_byok, other, venice]
    assert state.provider_funding_held("venice", now=1.0)
    assert not state.provider_funding_held("together", now=1.0)


def test_funding_hold_lapses_and_is_released_by_a_served_request() -> None:
    state = RoutingState()
    state.hold_provider_funding("venice", now=0.0)
    assert state.provider_funding_held("venice", now=PROVIDER_FUNDING_HOLD_SECONDS - 1)
    assert not state.provider_funding_held("venice", now=PROVIDER_FUNDING_HOLD_SECONDS)

    state.hold_provider_funding("venice", now=0.0)
    state.release_provider_funding("venice")
    assert not state.provider_funding_held("venice", now=1.0)


def test_route_failure_class_funding_tokens() -> None:
    assert gateway._route_failure_is_funding("upstream_4xx;http=402")
    assert gateway._route_failure_is_funding("upstream_4xx;http=400;funding")
    assert not gateway._route_failure_is_funding("upstream_4xx;http=400;code=invalid_request_error")
    assert not gateway._route_failure_is_funding("upstream_5xx;http=502")
    assert not gateway._route_failure_is_funding("upstream_4xx;http=4021")


# Functional: authorize -> refund/settle -> authorize through the gateway API.


@pytest.fixture
def two_prepaid_hosts(monkeypatch: pytest.MonkeyPatch) -> tuple[ModelEndpoint, ModelEndpoint]:
    drop_routes(monkeypatch, _MODEL)
    venice = serve_on_fixture_route(monkeypatch, _MODEL, "venice", author="venice")
    other = serve_on_fixture_route(monkeypatch, _MODEL, "together", author="venice")
    return venice, other


def _authorize(client, key, model: str = _MODEL, **overrides):
    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"], "model": model, "route_type": "chat.completions",
            "estimated_input_tokens": 10, "max_output_tokens": 10, **overrides,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _first_with_provider(client, key, provider: str):
    # Put the named host first explicitly, so the test does not depend on the
    # default ranking between the two fixture hosts.
    data = _authorize(client, key, provider={"order": [provider]})
    assert data["provider"] == provider
    return data


def _only_venice(client, key):
    # One prepaid candidate, as for the incident's Venice-only models.
    data = _authorize(client, key, provider={"order": ["venice"], "allow_fallbacks": False})
    assert _candidate_providers(data) == ["venice"]
    return data


def _candidate_providers(data) -> list[str]:
    return [route["provider"] for route in data["route_candidates"]]


def test_prepaid_402_refund_moves_the_provider_behind_other_hosts(two_prepaid_hosts) -> None:
    venice, other = two_prepaid_hosts
    client, key = _client_and_key()
    data = _only_venice(client, key)

    response = client.post("/v1/internal/gateway/refund", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": venice.id,
        "error_status": 402,
        "error_type": "provider_error",
    })
    assert response.status_code == 200, response.text
    assert gateway.ROUTING_STATE.provider_funding_held("venice")

    # Even an explicit preference for the dry host no longer puts it first;
    # it stays authorized as the last resort.
    after = _authorize(client, key, provider={"order": ["venice"]})
    assert after["provider"] == "together"
    assert _candidate_providers(after)[-1] == "venice"

    # A served prepaid request on the provider (the account was refilled)
    # returns it to rotation at once.
    response = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": after["authorization_id"],
        "selected_endpoint": venice.id,
        "actual_input_tokens": 10, "actual_output_tokens": 10,
        "route_type": "chat.completions",
    })
    assert response.status_code == 200, response.text
    assert not gateway.ROUTING_STATE.provider_funding_held("venice")
    assert _authorize(client, key, provider={"order": ["venice"]})["provider"] == "venice"


def test_gateway_reported_provider_funding_type_arms_the_hold(two_prepaid_hosts) -> None:
    # An updated gateway hides the provider's text and reports a neutral 503
    # with error_type provider_funding; that still says out of funds.
    venice, _ = two_prepaid_hosts
    client, key = _client_and_key()
    data = _only_venice(client, key)
    response = client.post("/v1/internal/gateway/refund", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": venice.id,
        "error_status": 503,
        "error_type": "provider_funding",
    })
    assert response.status_code == 200, response.text
    assert gateway.ROUTING_STATE.provider_funding_held("venice")


def test_ordinary_provider_failure_does_not_arm_the_hold(two_prepaid_hosts) -> None:
    venice, _ = two_prepaid_hosts
    client, key = _client_and_key()
    data = _only_venice(client, key)
    response = client.post("/v1/internal/gateway/refund", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": venice.id,
        "error_status": 503,
        "error_type": "provider_error",
    })
    assert response.status_code == 200, response.text
    assert not gateway.ROUTING_STATE.provider_funding_held("venice")
    assert _authorize(client, key, provider={"order": ["venice"]})["provider"] == "venice"


def test_refund_with_several_prepaid_providers_names_no_dry_provider(two_prepaid_hosts) -> None:
    # A gateway refund names the primary route, whichever candidate's error it
    # carries: with two prepaid providers tried it cannot say which ran dry,
    # so it must not demote the primary.
    _, other = two_prepaid_hosts
    client, key = _client_and_key()
    data = _first_with_provider(client, key, "together")
    assert set(_candidate_providers(data)) == {"together", "venice"}
    response = client.post("/v1/internal/gateway/refund", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": other.id,
        "error_status": 402,
        "error_type": "provider_error",
    })
    assert response.status_code == 200, response.text
    assert not gateway.ROUTING_STATE.provider_funding_held("together")
    assert not gateway.ROUTING_STATE.provider_funding_held("venice")


def test_fallback_away_from_a_dry_host_arms_the_hold(two_prepaid_hosts) -> None:
    venice, other = two_prepaid_hosts
    client, key = _client_and_key()
    data = _first_with_provider(client, key, "venice")
    response = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": other.id,
        "actual_input_tokens": 10, "actual_output_tokens": 10,
        "route_type": "chat.completions",
        "route_fallbacks": 1,
        "route_failures": [f"venice|{venice.id}|upstream_4xx;http=402;funding"],
    })
    assert response.status_code == 200, response.text
    assert gateway.ROUTING_STATE.provider_funding_held("venice")
    assert not gateway.ROUTING_STATE.provider_funding_held("together")


def test_route_failures_for_routes_the_authorization_never_held_are_ignored(
    two_prepaid_hosts, monkeypatch: pytest.MonkeyPatch,
) -> None:
    venice, other = two_prepaid_hosts
    stranger = serve_on_fixture_route(
        monkeypatch, _VENICE_ONLY, "deepinfra", author="venice",
    )
    client, key = _client_and_key()
    data = _first_with_provider(client, key, "venice")
    response = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": venice.id,
        "actual_input_tokens": 10, "actual_output_tokens": 10,
        "route_type": "chat.completions",
        "route_fallbacks": 1,
        "route_failures": [f"deepinfra|{stranger.id}|upstream_4xx;http=402;funding"],
    })
    assert response.status_code == 200, response.text
    assert not gateway.ROUTING_STATE.provider_funding_held("deepinfra")


def test_byok_402_is_the_customers_account_and_never_holds_prepaid_routes(
    two_prepaid_hosts,
) -> None:
    venice, _ = two_prepaid_hosts
    client, key = _client_and_key()
    data = _first_with_provider(client, key, "venice")
    response = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": data["authorization_id"],
        "selected_endpoint": venice.id,
        "actual_input_tokens": 10, "actual_output_tokens": 10,
        "route_type": "chat.completions",
        "route_fallbacks": 1,
        "route_failures": [f"venice|{_MODEL}@venice/byok|upstream_4xx;http=402"],
    })
    assert response.status_code == 200, response.text
    assert not gateway.ROUTING_STATE.provider_funding_held("venice")


def test_a_venice_only_model_keeps_its_held_route_as_the_last_resort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_routes(monkeypatch, _VENICE_ONLY)
    only = serve_on_fixture_route(monkeypatch, _VENICE_ONLY, "venice", author="venice")
    client, key = _client_and_key()
    gateway.ROUTING_STATE.hold_provider_funding("venice")
    data = _authorize(client, key, model=_VENICE_ONLY)
    # Still authorized: the gateway tries it and, if the account is still dry,
    # answers with a neutral provider-unavailable error, not Venice's text.
    assert data["endpoint_id"] == only.id


_MISSING_ENDPOINT_ID = f"{_MODEL}@missing/prepaid"
_TRACKED_PROVIDERS = ("venice", "together", "deepinfra")


@pytest.fixture
def funding_routes(monkeypatch: pytest.MonkeyPatch) -> dict[str, ModelEndpoint]:
    drop_routes(monkeypatch, _MODEL)
    venice = serve_on_fixture_route(monkeypatch, _MODEL, "venice", author="venice")
    venice_alt = ModelEndpoint(
        id=f"{_MODEL}@venice/prepaid-alt",
        model_id=_MODEL,
        provider="venice",
        usage_type="Credits",
        upstream_id="fixture-venice-alt",
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=3_000_000,
    )
    monkeypatch.setitem(MODEL_ENDPOINTS, venice_alt.id, venice_alt)
    venice_byok = serve_on_fixture_route(
        monkeypatch, _MODEL, "venice", author="venice", usage_type="BYOK",
    )
    together = serve_on_fixture_route(monkeypatch, _MODEL, "together", author="venice")
    together_byok = serve_on_fixture_route(
        monkeypatch, _MODEL, "together", author="venice", usage_type="BYOK",
    )
    deepinfra = serve_on_fixture_route(monkeypatch, _MODEL, "deepinfra", author="venice")
    return {
        "venice": venice,
        "venice_alt": venice_alt,
        "venice_byok": venice_byok,
        "together": together,
        "together_byok": together_byok,
        "deepinfra": deepinfra,
    }


def _run_funding_settlement(
    monkeypatch: pytest.MonkeyPatch,
    *,
    primary: ModelEndpoint,
    candidate_ids: list[str],
    selected: ModelEndpoint,
    success: bool,
    route_failures: Any = None,
    error_status: int | None = None,
    error_type: str | None = None,
    pre_hold: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    user = STORE.ensure_user("funding-hold@example.test", trial_credit_microdollars=1_000_000)
    workspace_id = next(iter(STORE.workspaces))
    _raw, api_key = STORE.create_api_key(
        workspace_id=workspace_id, name="funding-hold", creator_user_id=user.id,
    )
    reservation = STORE.reserve(workspace_id, api_key.hash, 100_000)
    auth = STORE.create_gateway_authorization(
        workspace_id=workspace_id,
        key_hash=api_key.hash,
        model_id=primary.model_id,
        provider=primary.provider,
        usage_type=UsageType.for_endpoint(primary),
        estimated_microdollars=100_000,
        credit_reservation_id=reservation.id,
        key_reserved_microdollars=0,
        requested_model_id=primary.model_id,
        candidate_model_ids=[primary.model_id],
        region="us-central1",
        endpoint_id=primary.id,
        candidate_endpoint_ids=list(candidate_ids),
    )
    for provider in pre_hold:
        gateway.ROUTING_STATE.hold_provider_funding(provider)

    calls: list[tuple[str, str]] = []
    real_hold = gateway.ROUTING_STATE.hold_provider_funding
    real_release = gateway.ROUTING_STATE.release_provider_funding

    def record_hold(provider: str, *args: Any, **kwargs: Any) -> None:
        calls.append(("hold", provider))
        real_hold(provider, *args, **kwargs)

    def record_release(provider: str, *args: Any, **kwargs: Any) -> None:
        calls.append(("release", provider))
        real_release(provider, *args, **kwargs)

    monkeypatch.setattr(gateway.ROUTING_STATE, "hold_provider_funding", record_hold)
    monkeypatch.setattr(gateway.ROUTING_STATE, "release_provider_funding", record_release)

    payload: dict[str, Any] = {
        "authorization_id": auth.id,
        "selected_endpoint": selected.id,
        "route_type": "chat.completions",
    }
    if success:
        payload["actual_input_tokens"] = 10
        payload["actual_output_tokens"] = 10
    else:
        payload["error_status"] = error_status
        payload["error_type"] = error_type
    if route_failures is not None:
        payload["route_failures"] = route_failures

    body = GatewaySettleRequest.model_validate(payload)
    response = gateway._settle_gateway_authorization(
        body, success=success, settings=Settings(environment="test"),
    )
    assert response["data"]["settled"] is True
    assert response["data"]["finalization_outcome"] == ("settled" if success else "refunded")
    return calls


def _candidate_id(routes: dict[str, ModelEndpoint], name: str) -> str:
    return _MISSING_ENDPOINT_ID if name == "missing" else routes[name].id


def _rf(provider: str, endpoint_id: str, cls: str = "upstream_4xx;http=402") -> str:
    return f"{provider}|{endpoint_id}|{cls}"


@dataclass(frozen=True)
class _RouteFailureCase:
    name: str
    failures: Callable[[dict[str, ModelEndpoint]], Any]
    expected_calls: tuple[tuple[str, str], ...]
    expected_held: frozenset[str]
    primary: str = "together"
    candidates: tuple[str, ...] = ("venice", "together")
    selected: str = "together"
    success: bool = True
    pre_hold: tuple[str, ...] = ()


_ROUTE_FAILURE_CASES = (
    _RouteFailureCase(
        "padded_token",
        lambda r: [_rf("venice", r["venice"].id, "upstream_4xx; http=402 ")],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "refund_fallback_failure",
        lambda r: [_rf("venice", r["venice"].id)],
        (("hold", "venice"),), frozenset({"venice"}), success=False,
    ),
    _RouteFailureCase(
        "second_entry",
        lambda r: [_rf("venice", r["venice"].id, "upstream_5xx;http=503"), _rf("venice", r["venice"].id)],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "eighth_entry",
        lambda r: [*[_rf("venice", r["venice"].id, "upstream_5xx;http=503")] * 7, _rf("venice", r["venice"].id)],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "ninth_entry_ignored",
        lambda r: [*[_rf("venice", r["venice"].id, "upstream_5xx;http=503")] * 8, _rf("venice", r["venice"].id)],
        (("release", "together"),), frozenset(),
    ),
    _RouteFailureCase(
        "non_string_before_valid",
        lambda r: [123, _rf("venice", r["venice"].id)],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "malformed_before_valid",
        lambda r: [f"venice|{r['venice'].id}", _rf("venice", r["venice"].id)],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "pipe_in_classification",
        lambda r: [_rf("venice", r["venice"].id, "upstream_4xx;http=402;detail=a|b")],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "ordinary_503",
        lambda r: [_rf("venice", r["venice"].id, "upstream_5xx;http=503")],
        (("release", "together"),), frozenset(),
    ),
    _RouteFailureCase(
        "byok_failed_endpoint",
        lambda r: [_rf("venice", r["venice_byok"].id)],
        (("release", "together"),), frozenset(), candidates=("venice_byok", "together"),
    ),
    _RouteFailureCase(
        "unknown_endpoint_before_prepaid",
        lambda r: [_rf("missing", _MISSING_ENDPOINT_ID), _rf("venice", r["venice"].id)],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
        candidates=("missing", "venice", "together"),
    ),
    _RouteFailureCase(
        "byok_endpoint_before_prepaid",
        lambda r: [_rf("venice", r["venice_byok"].id), _rf("deepinfra", r["deepinfra"].id)],
        (("release", "together"), ("hold", "deepinfra")), frozenset({"deepinfra"}),
        candidates=("venice_byok", "deepinfra", "together"),
    ),
    _RouteFailureCase(
        "selected_byok_same_provider",
        lambda r: [_rf("venice", r["venice"].id)],
        (("hold", "venice"),), frozenset({"venice"}),
        primary="venice", candidates=("venice", "venice_byok"), selected="venice_byok",
    ),
    _RouteFailureCase(
        "same_provider_failure_on_refund",
        lambda r: [_rf("venice", r["venice"].id)],
        (("hold", "venice"),), frozenset({"venice"}),
        primary="venice", candidates=("venice", "together"), selected="venice", success=False,
    ),
    _RouteFailureCase(
        "prepaid_recovery_sibling_endpoint",
        lambda r: [_rf("venice", r["venice"].id)],
        (("release", "venice"),), frozenset(),
        primary="venice", candidates=("venice", "venice_alt"), selected="venice_alt",
        pre_hold=("venice",),
    ),
    _RouteFailureCase(
        "failed_provider_after_recovered",
        lambda r: [_rf("venice", r["venice"].id), _rf("deepinfra", r["deepinfra"].id)],
        (("release", "venice"), ("hold", "deepinfra")), frozenset({"deepinfra"}),
        primary="venice", candidates=("venice", "venice_alt", "deepinfra"),
        selected="venice_alt", pre_hold=("venice",),
    ),
    _RouteFailureCase(
        "two_failed_prepaid_providers",
        lambda r: [_rf("venice", r["venice"].id), _rf("deepinfra", r["deepinfra"].id)],
        (("release", "together"), ("hold", "venice"), ("hold", "deepinfra")),
        frozenset({"venice", "deepinfra"}),
        primary="venice", candidates=("venice", "deepinfra", "together"),
        selected="together",
    ),
    _RouteFailureCase(
        "reported_provider_prefix_ignored",
        lambda r: [_rf("deepinfra", r["venice"].id)],
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
    ),
    _RouteFailureCase(
        "integer_route_failures_does_not_raise",
        lambda _r: 7,
        (("release", "together"),), frozenset(),
    ),
)


@pytest.mark.parametrize("case", _ROUTE_FAILURE_CASES, ids=lambda case: case.name)
def test_settle_route_failures_funding_call_sequence(
    monkeypatch: pytest.MonkeyPatch,
    funding_routes: dict[str, ModelEndpoint],
    case: _RouteFailureCase,
) -> None:
    calls = _run_funding_settlement(
        monkeypatch,
        primary=funding_routes[case.primary],
        candidate_ids=[_candidate_id(funding_routes, name) for name in case.candidates],
        selected=funding_routes[case.selected],
        success=case.success,
        route_failures=case.failures(funding_routes),
        error_status=None if case.success else 503,
        error_type=None if case.success else "provider_error",
        pre_hold=case.pre_hold,
    )
    assert calls == list(case.expected_calls)
    held = {
        provider
        for provider in _TRACKED_PROVIDERS
        if gateway.ROUTING_STATE.provider_funding_held(provider)
    }
    assert held == set(case.expected_held)


@dataclass(frozen=True)
class _SelectedFundingCase:
    name: str
    primary: str
    candidates: tuple[str, ...]
    selected: str
    success: bool
    expected_calls: tuple[tuple[str, str], ...]
    expected_held: frozenset[str]
    error_status: int | None = None
    error_type: str | None = None
    failures: Callable[[dict[str, ModelEndpoint]], Any] | None = None
    pre_hold: tuple[str, ...] = ()


_SELECTED_FUNDING_CASES = (
    _SelectedFundingCase(
        "byok_candidate_not_competing_prepaid",
        "venice", ("venice", "together_byok"), "venice", False,
        (("hold", "venice"),), frozenset({"venice"}),
        error_status=402, error_type="provider_error",
    ),
    _SelectedFundingCase(
        "unknown_candidate_does_not_suppress_hold",
        "venice", ("venice", "missing"), "venice", False,
        (("hold", "venice"),), frozenset({"venice"}),
        error_status=402, error_type="provider_error",
    ),
    _SelectedFundingCase(
        "empty_candidate_list_uses_primary_endpoint",
        "venice", (), "venice", False,
        (("hold", "venice"),), frozenset({"venice"}),
        error_status=503, error_type="provider_error",
        failures=lambda r: [_rf("venice", r["venice"].id)],
    ),
    _SelectedFundingCase(
        "release_happens_with_fallback_failures",
        "venice", ("venice", "together"), "together", True,
        (("release", "together"), ("hold", "venice")), frozenset({"venice"}),
        failures=lambda r: [_rf("venice", r["venice"].id)],
        pre_hold=("together",),
    ),
    _SelectedFundingCase(
        "mixed_funding_refund_holds_selected_provider",
        "together_byok", ("together_byok", "venice"), "venice", False,
        (("hold", "venice"),), frozenset({"venice"}),
        error_status=402, error_type="provider_error",
    ),
    _SelectedFundingCase(
        "uppercase_funding_error_on_503",
        "venice", ("venice",), "venice", False,
        (("hold", "venice"),), frozenset({"venice"}),
        error_status=503, error_type="PROVIDER_FUNDING",
    ),
)


@pytest.mark.parametrize("case", _SELECTED_FUNDING_CASES, ids=lambda case: case.name)
def test_selected_route_funding_attribution(
    monkeypatch: pytest.MonkeyPatch,
    funding_routes: dict[str, ModelEndpoint],
    case: _SelectedFundingCase,
) -> None:
    calls = _run_funding_settlement(
        monkeypatch,
        primary=funding_routes[case.primary],
        candidate_ids=[_candidate_id(funding_routes, name) for name in case.candidates],
        selected=funding_routes[case.selected],
        success=case.success,
        route_failures=case.failures(funding_routes) if case.failures is not None else None,
        error_status=case.error_status,
        error_type=case.error_type,
        pre_hold=case.pre_hold,
    )
    assert calls == list(case.expected_calls)
    held = {
        provider
        for provider in _TRACKED_PROVIDERS
        if gateway.ROUTING_STATE.provider_funding_held(provider)
    }
    assert held == set(case.expected_held)
