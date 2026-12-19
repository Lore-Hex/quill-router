import pytest

from trusted_router.synthetic.probes import _rotation_error_type


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens", "temperature", "top_p"])
def test_unsupported_sampling_parameter_is_not_a_missing_route(field):
    assert _rotation_error_type(
        "invalid_request_error", 400,
        f"Unsupported parameter: '{field}' is not supported with this model.",
    ) == "probe_config_error"


def test_explicit_model_not_found_remains_an_unsupported_route():
    assert _rotation_error_type(
        "model_not_found", 404, "model does not exist",
    ) == "unsupported_route"


def test_overload_with_parameter_word_is_still_an_outage():
    assert _rotation_error_type(
        "service_unavailable_error", 503, "max_tokens processing temporarily unavailable",
    ) == "service_unavailable_error"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("error_type", ["invalid_request_error", "provider_error"])
def test_a_refused_key_is_not_a_probe_fault(error_type, status):
    assert _rotation_error_type(
        error_type, status, "Invalid or inactive API key", source="provider",
    ) == "provider_auth_config"
    assert _rotation_error_type(
        error_type, status, "Invalid or inactive API key",
    ) == "provider_auth_config"


def test_a_refusal_from_our_own_router_is_not_blamed_on_the_provider():
    assert _rotation_error_type(
        "invalid_request_error", 401, "missing header", source="router",
    ) == "probe_config_error"
    assert _rotation_error_type(
        "provider_error", 403, "denied", source="router",
    ) == "router_error"


def test_a_rejected_request_is_still_a_probe_fault():
    assert _rotation_error_type(
        "invalid_request_error", 400, "bad field",
    ) == "probe_config_error"
