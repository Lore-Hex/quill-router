from typing import Any

import pytest

from scripts.pricing.openai_catalog import discover_openai_chat_catalog
from scripts.pricing.providers.doubleword import CATALOG, MODEL_ID, NATIVE_ID, normalize_rows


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


def test_realtime_kimi_only(kimi: dict[str, Any]) -> None:
    raw = [kimi, {"id": "meta/muse-spark-open"}, {"id": "meta-models/Muse-Glimmer-30B"}]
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
