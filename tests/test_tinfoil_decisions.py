"""Native Tinfoil decisions are input-only, not chat model aliases."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.pricing.providers import tinfoil
from tests.pinned_manifests import build_manifest_rows, serve_manifest_rows
from tests.test_decide_models import _assert_no_financial_side_effects, _authorize
from trusted_router import dashboard, decision_model_page
from trusted_router.catalog import MODELS, endpoint_e2ee, endpoints_for_model
from trusted_router.catalog_data import model_origin_for_model_id
from trusted_router.catalog_privacy import served_by_model_vendor
from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid
from trusted_router.request_capabilities import endpoint_capabilities

CHECKPOINTS = {"small": "vllm-sr/d3-mini", "medium": "vllm-sr/d3-flash", "large": "vllm-sr/d3"}


def decision_row(size: str = "small", price: str = "0.02") -> dict:
    return {
        "id": f"decision-{size}", "name": f"Decision {size.title()}",
        "type": "decision", "context_window": 32_768, "hugging_face_id": CHECKPOINTS.get(size),
        "endpoints": ["/v1/decisions"], "multimodal": False,
        "pricing": {"inputTokenPricePer1M": price, "outputTokenPricePer1M": 0, "requestPrice": 0},
    }


def test_decisions_discovery_roundtrip_prices_capabilities_and_refresh(monkeypatch, tmp_path: Path) -> None:
    rows = [decision_row(size, price) for size, price in [("small", "0.02"), ("medium", "0.06"), ("large", "0.40")]]
    path = tmp_path / "tinfoil.json"
    path.write_text(json.dumps({"models": []}))
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": rows})
    result = tinfoil.fetch()
    tinfoil.write_provider_manifest(result)
    manifest = json.loads(path.read_text())["models"]
    models, endpoints = build_manifest_rows(monkeypatch, tmp_path / "catalog", "tinfoil", manifest)
    for size, price in [("small", 21_100), ("medium", 63_300), ("large", 422_000)]:
        model_id = f"tinfoil/decision-{size}"
        model = models[model_id]
        endpoint = endpoints[f"{model_id}@tinfoil/prepaid"]
        assert model.supports_decide and not model.supports_chat and not model.supports_embeddings
        assert model.context_length == 32_768
        assert model.output_modalities == ("decision",)
        assert endpoint.upstream_id == f"decision-{size}"
        assert endpoint.prompt_price_microdollars_per_million_tokens == price
        assert endpoint.completion_price_microdollars_per_million_tokens == 0
        assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens is None
        assert endpoint_e2ee(endpoint)
    rows[0]["pricing"]["inputTokenPricePer1M"] = "0.03"
    tinfoil.write_provider_manifest(tinfoil.fetch())
    refreshed = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert refreshed["tinfoil/decision-small"]["input_token_price_per_m"] == 30_000


@pytest.mark.parametrize("change", [
    {"hugging_face_id": "vllm-sr/d3"}, {"id": "Decision-Small"},
    {"type": "chat"}, {"endpoints": ["/v1/chat/completions"]}, {"endpoints": []},
    {"multimodal": True}, {"context_window": 0}, {"context_window": True},
    {"pricing": "invalid"}, {"pricing": None},
    {"pricing": {"inputTokenPricePer1M": "NaN", "outputTokenPricePer1M": 0, "requestPrice": 0}},
    {"pricing": {"inputTokenPricePer1M": 0, "outputTokenPricePer1M": 0, "requestPrice": 0}},
    {"pricing": {"inputTokenPricePer1M": "0.02", "outputTokenPricePer1M": 1, "requestPrice": 0}},
    {"pricing": {"inputTokenPricePer1M": "0.02", "outputTokenPricePer1M": 0, "requestPrice": 1}},
    {"pricing": {"inputTokenPricePer1M": "0.02", "outputTokenPricePer1M": "0.00000001", "requestPrice": 0}},
    {"pricing": {"inputTokenPricePer1M": "0.02", "outputTokenPricePer1M": 0, "requestPrice": "0.00000001"}},
    {"pricing": {"inputTokenPricePer1M": "0.02", "outputTokenPricePer1M": 0}},
    {"pricing": {"inputTokenPricePer1M": "0.02", "outputTokenPricePer1M": 0, "requestPrice": 0, "cachedInputTokenPricePer1M": "0.01"}},
])
def test_decisions_contract_drift_holds_only_the_affected_route(monkeypatch, tmp_path: Path, change: dict) -> None:
    rows = [decision_row(), decision_row("medium", "0.06")]
    path = tmp_path / "tinfoil.json"
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": rows})
    tinfoil.write_provider_manifest(tinfoil.fetch())
    rows[0].update(change)
    result = tinfoil.fetch()
    assert "tinfoil/decision-small" not in result.prices
    assert "tinfoil/decision-medium" in result.prices
    tinfoil.write_provider_manifest(result)
    current = {r["id"]: r for r in json.loads(path.read_text())["models"]}
    assert current["tinfoil/decision-small"]["routable"] is False
    assert current["tinfoil/decision-medium"].get("routable", True)


def test_unknown_decision_models_require_protocol_review(monkeypatch) -> None:
    row = decision_row("future")
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [row]})
    assert not any(model.startswith("tinfoil/decision") for model in tinfoil.fetch().prices)


def test_tinfoil_hosted_aliases_are_not_mistaken_for_the_model_author() -> None:
    for size in ("small", "medium", "large"):
        model_id = f"tinfoil/decision-{size}"
        assert not served_by_model_vendor(model_id, "tinfoil")
        origin = model_origin_for_model_id(model_id)
        assert origin is not None and origin.country is None
        assert origin.source_url == "https://docs.tinfoil.sh/models/available-models"
    assert served_by_model_vendor("tinfoil/decision-future", "tinfoil")


@pytest.mark.parametrize("change", [
    {"id": "tinfoil/decision-future"}, {"upstream_id": "decision-large"},
    {"input_modalities": ["image"]}, {"endpoints": ["chat/completions"]},
    {"output_token_price_per_m": 1}, {"cached_input_token_price_per_m": 1},
    {"price_tiers": []}, {"input_token_price_per_m": True}, {"fixed_request_price_microdollars": 1_000},
])
def test_catalog_rejects_invalid_decision_tariff_or_identity(change: dict) -> None:
    row = {
        "id": "tinfoil/decision-small", "upstream_id": "decision-small",
        "model_type": "decision", "endpoints": ["decide"], "context_length": 32_768,
        "hugging_face_id": "vllm-sr/d3-mini",
        "input_modalities": ["text"], "output_modalities": ["decision"],
        "input_token_price_per_m": 20_000, "output_token_price_per_m": 0,
    }
    assert decision_manifest_price_is_valid(row)
    invalid = deepcopy(row)
    invalid.update(change)
    assert not decision_manifest_price_is_valid(invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", ["small", "medium", "large"])
@pytest.mark.parametrize("route_type", ["decide", "chat.completions", "responses", "embeddings"])
@pytest.mark.parametrize("floor", ["confidential", "trusted"])
async def test_tinfoil_decisions_authorization_is_confidential_and_protocol_specific(
    size: str, route_type: str, floor: str, monkeypatch, tmp_path: Path,
) -> None:
    model_id = f"tinfoil/decision-{size}"
    path = tmp_path / "tinfoil.json"
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [decision_row(size)]})
    tinfoil.write_provider_manifest(tinfoil.fetch())
    serve_manifest_rows(monkeypatch, tmp_path / "catalog", "tinfoil", json.loads(path.read_text())["models"])
    response = await _authorize({
        "region": "us-central1",
        "model": model_id, "route_type": route_type,
        "estimated_input_tokens": 400, "max_output_tokens": 1,
        "provider": {"only": ["tinfoil"], "min_privacy": floor, "usage": "credits", "allow_fallbacks": False},
    })
    if route_type != "decide":
        assert response.status_code == 400, response.text
        _assert_no_financial_side_effects()
        return
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["provider"] == "tinfoil"
    assert payload["model"] == model_id
    assert payload["upstream_model"] == f"decision-{size}"
    assert payload["usage_type"] == "Credits"


def test_public_pages_describe_the_decision_offer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Its own rows: a refresh that holds the live model must not break this test.
    path = tmp_path / "tinfoil.json"
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [decision_row()]})
    tinfoil.write_provider_manifest(tinfoil.fetch())
    serve_manifest_rows(monkeypatch, tmp_path / "catalog", "tinfoil", json.loads(path.read_text())["models"])
    model = MODELS["tinfoil/decision-small"]
    (endpoint,) = endpoints_for_model(model.id)
    assert endpoint_capabilities(model, endpoint)["confidential"] is True
    assert dashboard._endpoint_price_range(
        [endpoint], "completion_price_microdollars_per_million_tokens"
    ).startswith("$0")
    html = client.get("/models/tinfoil/decision-small").text
    assert "the lowest Credits output price is $0" in html
    assert "output price is selected route" not in html
    assert "Output tokens are free." in html
    assert "Output tokens billed separately" not in html
    assert '"brand":{"@type":"Brand","name":"vllm-sr"}' in html.replace(": ", ":").replace(", ", ",")


@pytest.mark.parametrize("on_sale", [("small", "medium", "large"), ("large",), ()])
def test_decide_page_links_only_the_decisions_on_sale(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, on_sale: tuple[str, ...]
) -> None:
    listed = [f"tinfoil/decision-{size}" for size in on_sale]
    monkeypatch.setattr(decision_model_page, "dedicated_decision_models", lambda: listed)
    html = client.get("/docs/decide").text
    for size in CHECKPOINTS:
        assert (f'<a href="/models/tinfoil/decision-{size}">{size.title()}</a>' in html) is (size in on_sale)
    assert ("Tinfoil Decisions." in html) is bool(on_sale)
