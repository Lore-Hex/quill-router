import pytest

from scripts.pricing.openai_catalog import openai_model_price
from scripts.pricing.providers import lyber

MODEL = "deepseek-v4.1-flash-1017-abliterated"


def model():
    return {"id": MODEL, "owned_by": "lyber", "context_length": 1000,
            "lyber": {"ready": True, "max_output_tokens": 200},
            "billing": {"currency": "USDC", "price_version": "example-1",
                        "billing_policy": "inference-net-usage-v1",
                        "input_micro_usdc_per_million_tokens": 290000,
                        "output_micro_usdc_per_million_tokens": 990000,
                        "cached_input_micro_usdc_per_million_tokens": 29000}}


def test_native_identity_units_and_scope():
    row, = lyber.normalize_rows([model()])
    assert row["id"] == MODEL and lyber.canonical_model_id(MODEL) == "lyber/" + MODEL
    price = openai_model_price(row)
    assert price is not None
    assert (price.prompt_micro_per_m, price.completion_micro_per_m,
            price.tiers[0].prompt_cached_micro_per_m) == (290000, 990000, 29000)
    assert row["input_modalities"] == ["text"]
    assert row["max_output_tokens"] == 200


@pytest.mark.parametrize("field,value", [
    ("currency", "EUR"), ("price_version", " "), ("billing_policy", "unknown"),
    ("request_fee", 100), ("output_micro_usdc_per_million_tokens", 0),
    ("input_micro_usdc_per_million_tokens", True), ("cached_input_micro_usdc_per_million_tokens", -1),
    ("cached_input_micro_usdc_per_million_tokens", 290001),
])
def test_unknown_billing_contract_is_not_published(field, value):
    row = model()
    row["billing"][field] = value
    with pytest.raises(ValueError):
        lyber.normalize_rows([row])


def test_absent_cache_rate_does_not_invent_a_discount():
    row = model()
    del row["billing"]["cached_input_micro_usdc_per_million_tokens"]
    price = openai_model_price(lyber.normalize_rows([row])[0])
    assert price and price.tiers[0].prompt_cached_micro_per_m is None


def test_unreviewed_or_unready_models_never_enter_discovery():
    for native in ("kimi-k31-pro-abliterated", "hy4-flash-abliterated", "new-variant"):
        assert lyber.canonical_model_id(native) is None
        assert not lyber.normalize_rows([{**model(), "id": native}])
    row = model()
    row["lyber"]["ready"] = False
    assert lyber.normalize_rows([row]) == []
    with pytest.raises(ValueError):
        lyber.normalize_rows([model(), model()])


def test_catalog_is_managed_only_and_never_promises_zdr():
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.catalog_data import PROVIDERS
    from trusted_router.sentry_config import SENSITIVE_STRING_FRAGMENTS

    provider = PROVIDERS["lyber"]
    assert provider.supports_prepaid and not provider.supports_byok
    assert not provider.provider_zero_data_retention and not provider.provider_confidential_compute
    assert not provider.provider_e2ee and "lyber_api_key" in SENSITIVE_STRING_FRAGMENTS
    routes = [ep for ep in MODEL_ENDPOINTS.values() if ep.provider == "lyber"]
    assert routes and all(ep.usage_type == "Credits" for ep in routes)
    assert all(ep.model_id in lyber.CATALOG.spec.reviewed_unpriced_model_ids for ep in routes)
