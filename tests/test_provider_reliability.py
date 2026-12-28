from __future__ import annotations

import pytest

from trusted_router.catalog_data import ModelEndpoint
from trusted_router.provider_reliability import (
    FailureClass,
    FailureOwner,
    classify_provider_failure,
    is_provider_funding_failure,
    model_deadlines,
)


def test_failure_attribution_separates_provider_capacity_from_router_faults() -> None:
    overloaded = classify_provider_failure(
        status="error",
        error_type="rate_limit_error",
        error_status=429,
    )
    router = classify_provider_failure(
        status="error",
        error_type="router_error",
        error_status=503,
    )

    assert overloaded.owner is FailureOwner.PROVIDER
    assert overloaded.failure_class is FailureClass.PROVIDER_CAPACITY
    assert overloaded.capacity_rejected is True
    assert overloaded.counts_toward_provider_availability is True
    assert router.owner is FailureOwner.TRUSTEDROUTER
    assert router.failure_class is FailureClass.ROUTER_FAULT
    assert router.counts_toward_provider_availability is False


def test_provider_account_quota_is_owned_by_trustedrouter() -> None:
    result = classify_provider_failure(
        status="error",
        error_type="rate_limit_error",
        error_status=429,
        error_message="Account quota exceeded for this project",
    )

    assert result.owner is FailureOwner.TRUSTEDROUTER
    assert result.failure_class is FailureClass.TRUSTEDROUTER_CAPACITY
    assert result.capacity_rejected is True


def test_monitor_account_unavailable_is_a_router_fault_not_a_capacity_rejection() -> None:
    # The probe never reached the provider: this type is only emitted when the
    # MONITOR's own router account is unusable (probes.py, source == "router"
    # plus an "insufficient credits"/"invalid api key" message). It is monitor
    # trouble, so it must not read as an upstream capacity rejection — a bare
    # 402 still does, and that path is asserted alongside it here so removing
    # the redundant leg cannot quietly take the real one with it.
    monitor = classify_provider_failure(
        status="error",
        error_type="monitor_account_unavailable",
        error_status=None,
    )
    upstream_payment_required = classify_provider_failure(
        status="error",
        error_type="provider_error",
        error_status=402,
    )

    assert monitor.owner is FailureOwner.TRUSTEDROUTER
    assert monitor.failure_class is FailureClass.ROUTER_FAULT
    assert monitor.counts_toward_provider_availability is False
    assert monitor.capacity_rejected is False
    assert upstream_payment_required.failure_class is FailureClass.TRUSTEDROUTER_CAPACITY
    assert upstream_payment_required.capacity_rejected is True


def test_ambiguous_error_is_not_charged_to_provider() -> None:
    result = classify_provider_failure(
        status="error",
        error_type="mystery",
        error_status=None,
    )

    assert result.owner is FailureOwner.UNKNOWN
    assert result.counts_toward_provider_availability is False


def test_model_deadlines_are_model_specific_and_bounded() -> None:
    fast = model_deadlines("cerebras/gpt-oss-120b")
    normal = model_deadlines("meta/llama-3.3-70b")
    reasoning = model_deadlines("anthropic/claude-opus-4.8")

    assert fast.first_token_seconds == 15
    assert normal.first_token_seconds == 20
    assert reasoning.first_token_seconds == 45
    assert fast.completion_seconds < reasoning.completion_seconds


def test_provider_contract_deadlines_override_generic_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS

    endpoint = ModelEndpoint(
        id="test/deadline-model@neurometric/prepaid",
        model_id="test/deadline-model",
        provider="neurometric",
        usage_type="Credits",
        upstream_id="test/deadline-model",
        first_token_timeout_seconds=37,
        completion_timeout_seconds=456,
        stream_idle_timeout_seconds=12,
    )
    monkeypatch.setitem(MODEL_ENDPOINTS, endpoint.id, endpoint)

    deadlines = model_deadlines("test/deadline-model", provider="neurometric")

    assert deadlines.first_token_seconds == 37
    assert deadlines.completion_seconds == 456


def test_kimi_k3_has_reasoning_deadline_without_changing_other_models() -> None:
    for provider in ("nvidia-nim", "kimi", "novita"):
        deadlines = model_deadlines("moonshotai/kimi-k3", provider=provider)
        assert deadlines.first_token_seconds == 45
        assert deadlines.completion_seconds == 180
    assert model_deadlines("test/normal-model").first_token_seconds == 20


def test_abliterate_clever_has_reasoning_deadline_without_changing_its_siblings() -> None:
    clever = model_deadlines("abliterate/abliterate-0.3-clever", provider="abliterate")
    assert clever.first_token_seconds == 45
    assert clever.completion_seconds == 180
    balanced = model_deadlines("abliterate/abliterate-0.3-balanced", provider="abliterate")
    assert balanced.first_token_seconds == 20
    fast = model_deadlines("abliterate/abliterate-0.3-fast", provider="abliterate")
    assert fast.first_token_seconds == 15


def test_model_deadline_rejects_invalid_default() -> None:
    try:
        model_deadlines("test/model", default_first_token_seconds=0)
    except ValueError as exc:
        assert "positive" in str(exc)
    else:
        raise AssertionError("expected invalid timeout to fail")


_VENICE_OUT_OF_FUNDS = (
    "Insufficient USD or Diem balance to complete request. "
    "Visit https://venice.ai/settings/api to add credits."
)


@pytest.mark.parametrize(
    ("error_status", "error_type", "message"),
    [
        # Venice, incident 2026-11-18: a 402 in Venice's own words.
        (402, "provider_error", _VENICE_OUT_OF_FUNDS),
        # The same words with the status lost or rewritten on the way.
        (None, "provider_error", _VENICE_OUT_OF_FUNDS),
        (400, "invalid_request_error", _VENICE_OUT_OF_FUNDS),
        # Anthropic answers an empty prepaid account with a 400.
        (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."),
        # OpenAI answers it with a 429 insufficient_quota.
        (429, "insufficient_quota", "You exceeded your current quota, please check your plan."),
        # What an updated gateway reports once it hid the provider's text.
        (503, "provider_funding", None),
    ],
)
def test_provider_out_of_funds_on_a_prepaid_route_is_owned_by_trustedrouter(
    error_status: int | None, error_type: str, message: str | None,
) -> None:
    assert is_provider_funding_failure(
        error_status=error_status, error_type=error_type, error_message=message,
    )
    result = classify_provider_failure(
        status="error",
        error_type=error_type,
        error_status=error_status,
        error_message=message,
        usage_type="Credits",
    )

    assert result.owner is FailureOwner.TRUSTEDROUTER
    assert result.failure_class is FailureClass.TRUSTEDROUTER_CAPACITY
    assert result.counts_toward_provider_availability is False


def test_provider_out_of_funds_on_byok_is_the_customers_account() -> None:
    result = classify_provider_failure(
        status="error",
        error_type="provider_error",
        error_status=402,
        error_message=_VENICE_OUT_OF_FUNDS,
        usage_type="BYOK",
    )

    assert result.owner is FailureOwner.CUSTOMER
    assert result.failure_class is FailureClass.CUSTOMER_QUOTA
    assert result.counts_toward_provider_availability is False


@pytest.mark.parametrize(
    ("error_status", "error_type", "message"),
    [
        # TrustedRouter's own refusal of a customer is never provider funding.
        (402, "insufficient_credits", "Insufficient credits"),
        # Nor is the monitor's own router account being unusable.
        (None, "monitor_account_unavailable", "insufficient credits"),
        (429, "rate_limit_error", "Too many requests"),
        (503, "provider_error", "upstream overloaded"),
        (400, "invalid_request_error", "max_tokens is too large"),
    ],
)
def test_other_failures_are_not_provider_funding(
    error_status: int | None, error_type: str, message: str,
) -> None:
    assert not is_provider_funding_failure(
        error_status=error_status, error_type=error_type, error_message=message,
    )
