import json

import httpx
import pytest

from scripts.pricing.openai_catalog import openai_model_price
from scripts.pricing.providers import lyber
from tests.pinned_manifests import build_manifest_rows

MODEL = "deepseek-v4.1-flash-1017-abliterated"


def model():
    return {"id": MODEL, "object": "model", "owned_by": "lyber", "context_length": 1000,
            "lyber": {"ready": True, "max_output_tokens": 200, "offering": "hosted",
                      "hf_repo": "lyber-ai/deepseek-uncensored", "modified_weights": True},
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


def test_hosted_meter_rename_is_not_valid_for_self_hosted():
    row = model()
    row["billing"]["billing_policy"] = "lyber-hosted-usage-v1"
    assert lyber.normalize_rows([row]) == lyber.normalize_rows([model()])
    row["lyber"]["offering"] = "self_hosted"
    with pytest.raises(ValueError, match="unrecognized billing contract"):
        lyber.normalize_rows([row])


def test_absent_cache_rate_does_not_invent_a_discount():
    row = model()
    del row["billing"]["cached_input_micro_usdc_per_million_tokens"]
    price = openai_model_price(lyber.normalize_rows([row])[0])
    assert price and price.tiers[0].prompt_cached_micro_per_m is None


def test_unqualified_or_unready_models_never_enter_discovery():
    for native in ("kimi-k31-pro-abliterated", "auto", "other/model-abliterated", "new-variant"):
        assert lyber.canonical_model_id(native) is None
        assert not lyber.normalize_rows([{**model(), "id": native}])
    row = model()
    row["lyber"]["ready"] = False
    assert lyber.normalize_rows([row]) == []
    with pytest.raises(ValueError):
        lyber.normalize_rows([model(), model()])
    row = model()
    row["lyber"]["hf_repo"] = "Other/Kimi-uncensored"
    assert not lyber.normalize_rows([row])


@pytest.mark.parametrize("native", ["ergo-abliterated", "next-generation-abliterated"])
def test_discovers_new_ready_checkpoint_under_reviewed_billing_contract(native):
    row = {**model(), "id": native}
    row["lyber"].update(offering="self_hosted", hf_repo="lyber-ai/" + native)
    row["billing"].update(billing_policy="self-hosted-cache-v1",
                          input_micro_usdc_per_million_tokens=1100000,
                          cached_input_micro_usdc_per_million_tokens=330000,
                          output_micro_usdc_per_million_tokens=3330000)
    normalized, = lyber.normalize_rows([row])
    assert lyber.canonical_model_id(normalized["id"]) == "lyber/" + native
    price = openai_model_price(normalized)
    assert price and (price.prompt_micro_per_m, price.tiers[0].prompt_cached_micro_per_m,
                      price.completion_micro_per_m) == (1100000, 330000, 3330000)
    row["lyber"]["offering"] = "hosted"
    with pytest.raises(ValueError, match="billing contract"):
        lyber.normalize_rows([row])


def test_disputed_ergo_offer_cannot_freeze_or_qualify_1214(tmp_path, monkeypatch):
    from scripts.pricing.providers import _direct_openai as direct

    adapter = direct.DirectOpenAIProvider(lyber.CATALOG.spec, manifest_path=tmp_path / "lyber.json")
    ergo = {**model(), "id": "ergo-abliterated"}
    ergo["billing"].update(price_version="ergo-abliterated-20261202-v1", billing_policy="self-hosted-cache-v1")
    native = "deepseek-v4.1-flash-1214-abliterated"
    rows = [ergo, {**model(), "id": native}]
    calls = []
    monkeypatch.setenv("LYBER_API_KEY", "test-credential")
    monkeypatch.setattr(direct, "fetch_json", lambda *a, **kw: {"data": rows})
    monkeypatch.setattr(direct, "probe_openai_chat", lambda **kw: not calls.append(kw["model"]))
    result = adapter.fetch()
    assert set(result.prices) == {"lyber/" + native}
    assert calls == [native]
    adapter.write_provider_manifest(result)
    published = {r["id"]: r for r in json.loads(adapter.manifest_path.read_text())["models"]}
    assert published["lyber/ergo-abliterated"]["routable"] is False
    assert published["lyber/" + native]["routable"] is True
    assert published["lyber/ergo-abliterated"]["routable_reason"] == "price-unavailable"
    _, endpoints = build_manifest_rows(monkeypatch, tmp_path, "lyber", published.values())
    assert {endpoint.model_id for endpoint in endpoints.values()} == {"lyber/" + native}
    ergo["billing"]["price_version"] += "-unreviewed"
    with pytest.raises(ValueError, match="billing contract"):
        adapter.fetch()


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
    assert all(ep.upstream_id and ep.model_id == lyber.canonical_model_id(ep.upstream_id) for ep in routes)


@pytest.mark.parametrize("exact", [True, False])
def test_refresh_admits_only_the_requested_checkpoint(tmp_path, monkeypatch, exact):
    from scripts.pricing.providers import _direct_openai as direct

    native = "fresh-checkpoint-abliterated"
    adapter = direct.DirectOpenAIProvider(lyber.CATALOG.spec, manifest_path=tmp_path / "lyber.json")
    rows = [{**model(), "id": native}, {**model(), "id": "kimi-k31-pro-abliterated"}]
    monkeypatch.setenv("LYBER_API_KEY", "test-credential")
    monkeypatch.setattr(direct, "fetch_json", lambda *a, **kw: {"data": rows})
    calls = []

    def respond(url, *, headers, json, timeout):
        calls.append(json["model"])
        assert url == "https://api.lyber.ai/v1/chat/completions"
        return httpx.Response(200, json={
            "model": native if exact else "stock-checkpoint", "choices": [{"message": {"content": "PONG"}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 9},
        })

    monkeypatch.setattr(httpx, "post", respond)
    adapter.write_provider_manifest(adapter.fetch())
    entry, = json.loads(adapter.manifest_path.read_text())["models"]
    assert calls == [native]
    assert (entry["id"], entry["upstream_id"]) == ("lyber/" + native, native)
    assert entry["routable"] is exact
    if not exact:
        assert entry["routable_reason"] == "provider-canary-failed"
