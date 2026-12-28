from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.deepinfra_native import decision_row
from scripts.pricing.providers import deepinfra
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
from trusted_router.provider_manifest_policy import (
    decision_manifest_price_is_valid,
    provider_manifest_row_pricing_deadlines,
)

MODEL = "nvidia/nemotron-3.5-decision-8b"
NATIVE = "nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4"
OFFER: dict[str, Any] = {
    "model_name": NATIVE, "type": "decision", "max_tokens": 131072,
    "pricing": {"type": "tokens", "cents_per_input_token": 0.0000042, "cents_per_output_token": 0,
                "short": "$0.042 / 1M tokens", "discount": None, "rate_per_input_token_cached": None},
}


def test_only_prepaid_decision_with_input_only_markup() -> None:
    model = MODELS[MODEL]
    assert model.supports_decide and not model.supports_chat
    route, = [e for e in MODEL_ENDPOINTS.values() if e.model_id == MODEL or e.upstream_id == NATIVE]
    assert (route.provider, route.usage_type, route.upstream_id) == ("deepinfra", "Credits", NATIVE)
    assert route.context_length == 131072
    assert route.prompt_price_microdollars_per_million_tokens == 44_310
    assert route.completion_price_microdollars_per_million_tokens == 0
    assert route.catalog_valid_until is not None
    assert route.catalog_is_current(at=route.catalog_valid_until - timedelta(seconds=1))
    assert not route.catalog_is_current(at=route.catalog_valid_until)


@pytest.mark.asyncio
async def test_gateway_pins_decide_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests.pinned_manifests import serve_manifest_rows
    from tests.test_decide_models import _authorize

    row = decision_row(MODEL, OFFER, datetime.now(UTC))
    assert row is not None
    serve_manifest_rows(monkeypatch, tmp_path, "deepinfra", [row])
    request = {
        "model": MODEL, "route_type": "decide", "estimated_input_tokens": 390, "max_output_tokens": 3,
        "region": "us-central1", "provider": {"only": ["deepinfra"], "allow_fallbacks": False, "usage": "credits"},
    }
    response = await _authorize(request)
    assert response.status_code == 200, response.text
    candidate, = response.json()["data"]["route_candidates"]
    assert (candidate["model"], candidate["endpoint_id"], candidate["upstream_model"], candidate["usage_type"]) == (
        MODEL, f"{MODEL}@deepinfra/prepaid", NATIVE, "Credits",
    )
    for change in ({"route_type": "chat.completions"}, {"region": "aws-eu-west-1"}, {"region": "azure-uaenorth"}):
        assert (await _authorize(request | change)).status_code == 400


def test_native_tariff_wins_over_chat_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deepinfra, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(deepinfra, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(deepinfra, "_native_rows", lambda client: {NATIVE: OFFER})
    monkeypatch.setattr(deepinfra, "catalog_get", lambda *a, **kw: deepinfra.httpx.Response(
        200, json={"data": [{"id": mid, "metadata": {"pricing": {"input_tokens": 1, "output_tokens": 2}}}
                            for mid in (NATIVE, MODEL)]}, request=deepinfra.httpx.Request("GET", deepinfra.URL),
    ))
    result = deepinfra.fetch()
    assert not result.price_index_model_ids
    assert set(result.prices) == {MODEL}
    assert result.prices[MODEL].prompt_micro_per_m == 42_000
    assert result.prices[MODEL].completion_micro_per_m == 0
    row = deepinfra._DISCOVERED_MANIFEST_ROWS[MODEL]
    assert row["upstream_id"] == NATIVE and decision_manifest_price_is_valid(row)
    assert MODEL in provider_manifest_row_pricing_deadlines("deepinfra", {"models": [row]})
    for change in ({"upstream_id": MODEL}, {"pricing_valid_until": None}, {"pricing_source": "other"},
                   {"endpoints": ["chat/completions"]}, {"input_token_price_per_m": 1}):
        assert not decision_manifest_price_is_valid(row | change)


@pytest.mark.parametrize("change", [
    {"model_name": MODEL}, {"type": "text-generation"}, {"private": True}, {"max_tokens": 262144},
    {"replaced_by": "other"}, {"deprecated": 1},
    *({"pricing": OFFER["pricing"] | change} for change in (
        {"discount": 0.5}, {"short": "$0.42 / 1M tokens"}, {"cents_per_input_token": 0.000042},
        {"cents_per_output_token": 1}, {"rate_per_input_token_cached": 0.5}, {"table": []},
    )),
])
def test_unsupported_native_offer_does_not_renew(change: dict[str, Any]) -> None:
    assert decision_row(MODEL, OFFER | change, datetime.now(UTC)) is None
