import json
from typing import Any

import pytest

from scripts.pricing.openai_catalog import discover_openai_chat_catalog
from scripts.pricing.providers import _direct_openai, doubleword
from scripts.pricing.providers.doubleword import CATALOG, MODEL_ID, NATIVE_ID, normalize_rows
from trusted_router.doubleword import EMBEDDING_ID, REVIEWED_MODELS


@pytest.fixture
def kimi() -> dict[str, Any]:
    tier = {"is_active": True, "input_price_per_token": "0.00000200",
            "output_price_per_token": "0.00001000", "api_key_purpose": "realtime"}
    return {"id": NATIVE_ID, "tariffs": [
        {**tier, "api_key_purpose": "batch", "completion_window": "24h", "input_price_per_token": "0.000001"},
        {**tier, "api_key_purpose": "playground", "input_price_per_token": "0"},
        {**tier, "is_active": False, "input_price_per_token": "0.00004"}, tier,
    ], "cache_pricing": {"enabled": True, "read_multiplier": "0.1000", "write_multiplier_5m": "1",
                         "write_multiplier_1h": "1.0000", "write_multiplier_24h": "1"}}


def test_realtime_only(kimi: dict[str, Any]) -> None:
    raw = [kimi, {"id": "org/batch-only", "tariffs": kimi["tariffs"][:1]}, {"id": "org/unsupported"}]
    upstream: dict[str, str] = {}
    prices, models = discover_openai_chat_catalog(
        normalize_rows(raw), explicit_map=CATALOG.spec.explicit_model_map, upstream_id_map=upstream,
    )
    assert set(models) == {MODEL_ID}
    assert upstream == {MODEL_ID: NATIVE_ID}
    price = prices[MODEL_ID]
    assert price.prompt_micro_per_m == 2_000_000
    assert price.completion_micro_per_m == 10_000_000
    assert price.tiers[0].prompt_cached_micro_per_m == 200_000
    assert CATALOG.spec.canary_extra_body["service_tier"] == "priority"


def test_rejects_ambiguous_or_missing_realtime(kimi: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="one active realtime"):
        normalize_rows([kimi, {"id": "meta-models/Muse-Glimmer-30B"}])
    with pytest.raises(ValueError, match="one exact"):
        normalize_rows([kimi, kimi])
    with pytest.raises(ValueError, match="one exact"):
        normalize_rows([{"id": "moonshotai/Kimi-K3"}])
    tariffs = kimi["tariffs"]
    for invalid in (tariffs[:-1], [*tariffs, tariffs[-1]]):
        with pytest.raises(ValueError, match="one active realtime"):
            normalize_rows([{**kimi, "tariffs": invalid}])


@pytest.mark.parametrize("field,value", [
    ("output_price_per_token", "0"), ("input_price_per_token", "NaN"),
    ("output_price_per_token", "-1"), ("input_price_per_token", "0.0000000000001"),
    ("output_price_per_token", None), ("currency", "EUR"), ("completion_window", "24h"),
])
def test_rejects_unbillable_tariff(kimi: dict[str, Any], field: str, value: Any) -> None:
    kimi["tariffs"][-1][field] = value
    with pytest.raises(ValueError):
        normalize_rows([kimi])


@pytest.mark.parametrize("field,value", [
    ("write_multiplier_1h", "1.5"), ("write_multiplier_7d", "2"),
    ("read_multiplier", "Infinity"), ("read_multiplier", "1.1"), ("enabled", "true"),
])
def test_rejects_unsupported_cache_pricing(kimi: dict[str, Any], field: str, value: Any) -> None:
    kimi["cache_pricing"][field] = value
    with pytest.raises(ValueError):
        normalize_rows([kimi])


def test_doubleword_exact_managed_zdr_endpoint() -> None:
    from dataclasses import replace

    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.catalog_privacy import endpoint_privacy_tier
    from trusted_router.provider_contracts import provider_model_available_from_gateway_region

    ep = MODEL_ENDPOINTS[f"{MODEL_ID}@doubleword/prepaid"]
    assert (ep.id, ep.upstream_id, ep.usage_type) == (f"{MODEL_ID}@doubleword/prepaid", NATIVE_ID, "Credits")
    assert endpoint_privacy_tier(ep) == 2
    for other in (replace(ep, upstream_id="unreviewed"), replace(ep, model_id="other/model"),
                  replace(ep, usage_type="BYOK")):
        assert endpoint_privacy_tier(other) == 0
    for model in ("meta/muse-ember", "meta-models/muse-ember"):
        ember = MODEL_ENDPOINTS.get(f"{model}@doubleword/prepaid")
        if ember is not None:
            assert ember.upstream_id.casefold().endswith("/muse-ember")
    for region in ("us-central1", "us-east4", "us-west1", "europe-west4"):
        assert provider_model_available_from_gateway_region(ep.provider, ep.model_id, region)
    for region in ("", "aws-eu-west-1", "azure-australiaeast"):
        assert not provider_model_available_from_gateway_region(ep.provider, ep.model_id, region)


@pytest.mark.live_catalog
def test_reviewed_realtime_routes_are_exact() -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
    from trusted_router.catalog_privacy import endpoint_privacy_tier

    active = {
        row["id"]: row["upstream_id"]
        for row in json.loads(doubleword.MANIFEST_PATH.read_text())["models"]
        if row.get("routable") is True
    }
    assert active[MODEL_ID] == NATIVE_ID
    assert set(active) == {ep.model_id for ep in MODEL_ENDPOINTS.values() if ep.provider == "doubleword"}
    reviewed = {model: upstream for upstream, model in REVIEWED_MODELS.items()}
    for model, upstream in active.items():
        ep = MODEL_ENDPOINTS[f"{model}@doubleword/prepaid"]
        assert ep.upstream_id == upstream and ep.usage_type == "Credits"
        if model in reviewed:
            assert reviewed[model] == upstream
        assert endpoint_privacy_tier(ep) == (2 if model in reviewed else 0)
        assert f"{model}@doubleword/byok" not in MODEL_ENDPOINTS
        assert MODELS[model].supports_embeddings == (upstream == EMBEDDING_ID)
    assert all(ep.upstream_id != "RecursiveSI/flint" for ep in MODEL_ENDPOINTS.values() if ep.provider == "doubleword")


def test_dynamic_realtime_inventory(kimi, tmp_path, monkeypatch):
    from trusted_router.managed_retention import managed_retention_policy

    native = "Example/Next-Chat"
    future = {**kimi, "id": native, "cache_pricing": {**kimi["cache_pricing"],
        "write_multiplier_5m": "1.25", "write_multiplier_1h": "2", "write_multiplier_24h": "2.5"}}
    embedded = {"id": EMBEDDING_ID, "tariffs": [{**kimi["tariffs"][-1],
        "input_price_per_token": "0.00000004", "output_price_per_token": "0"}],
        "cache_pricing": {"enabled": False}}
    rows = [kimi, {**kimi, "id": "RecursiveSI/flint"}, future, embedded, {"id": "org/batch", "tariffs": []}]
    catalog = doubleword.DoublewordCatalog(CATALOG.spec, manifest_path=tmp_path / "doubleword.json")
    monkeypatch.setenv("DOUBLEWORD_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **kw: {"data": rows})
    checked = []

    def probe(**kwargs):
        assert kwargs["extra_body"]["service_tier"] == "priority"
        assert kwargs["require_model_match"] and kwargs["require_usage"]
        checked.append(kwargs["model"])
        return True

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    monkeypatch.setattr(doubleword, "_probe_embedding", lambda key: key == "fixture")
    result = catalog.fetch()
    catalog.write_provider_manifest(result)
    assert set(checked) == {NATIVE_ID, native}
    assert result.price_index_model_ids == {MODEL_ID, "example/next-chat"}
    assert result.prices["example/next-chat"].tiers[0].prompt_cached_micro_per_m == 200_000
    actual = {m["upstream_id"]: m for m in json.loads(catalog.manifest_path.read_text())["models"]}
    assert set(actual) == {native, NATIVE_ID, EMBEDDING_ID}
    assert actual[native]["routable"] and actual[EMBEDDING_ID]["endpoints"] == ["embeddings"]
    assert actual[EMBEDDING_ID]["input_token_price_per_m"] == 40_000
    assert actual[EMBEDDING_ID]["output_token_price_per_m"] == 0
    policy = managed_retention_policy("doubleword", "example/next-chat", native, "Credits")
    assert policy is not None and policy.mode == "unverified"
    checked.clear()
    rows.append({**future, "id": "Example/Later"})
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: checked.append(kw["model"]) or False)
    catalog.fetch()
    assert checked == ["Example/Later"]
    assert catalog.discovered_rows["example/later"]["routable"] is False


def test_doubleword_exact_id_collisions_rejected(kimi):
    with pytest.raises(ValueError, match="ambiguous"):
        normalize_rows([kimi, {**kimi, "id": NATIVE_ID.lower()}])
    with pytest.raises(ValueError, match="ambiguous"):
        normalize_rows([kimi, {**kimi, "id": "New/Model"}, {**kimi, "id": "new/model"}])
