"""Keep Tinfoil's undated 1017 alias separate from its dedicated 1214 route."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.pricing.providers import tinfoil
from tests.pinned_manifests import build_manifest_rows
from trusted_router import catalog_ingest
from trusted_router.catalog import endpoint_confidential_compute, endpoint_e2ee

BASE = "deepseek/deepseek-v4.1-flash"
DATED = BASE + "-1017"
NATIVE = "deepseek-v4-1-flash"


@pytest.fixture
def catalog_row() -> dict:
    return {
        "id": NATIVE,
        "name": "DeepSeek V4.1 Flash",
        "description": "DeepSeek V4.1 Flash (1017), an efficient MoE model",
        "type": "chat",
        "context_window": 1_048_576,
        "endpoints": ["/v1/chat/completions", "/v1/responses"],
        "reasoning": True,
        "tool_calling": True,
        "multimodal": True,
        "pricing": {
            "inputTokenPricePer1M": "0.65",
            "cachedInputTokenPricePer1M": "0.13",
            "outputTokenPricePer1M": "1.45",
            "requestPrice": 0,
        },
    }


def test_revision_discovery_keeps_undated_callers_and_confidential_route(
    monkeypatch, tmp_path: Path, catalog_row: dict,
) -> None:
    path = tmp_path / "tinfoil.json"
    path.write_text(json.dumps({"models": []}))
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [catalog_row]})
    result = tinfoil.fetch()
    assert result.prices[BASE] == result.prices[DATED]
    assert tinfoil.UPSTREAM_ID_MAP[DATED] == NATIVE
    tinfoil.write_provider_manifest(result)
    rows = json.loads(path.read_text())["models"]
    assert {row["id"] for row in rows} == {BASE, DATED}
    _, endpoints = build_manifest_rows(monkeypatch, tmp_path / "catalog", "tinfoil", rows)
    for model in (BASE, DATED):
        endpoint = endpoints[f"{model}@tinfoil/prepaid"]
        assert endpoint.upstream_id == NATIVE
        assert endpoint.input_modalities == ("text", "image")
        assert endpoint_confidential_compute(endpoint)
        assert endpoint_e2ee(endpoint)
        assert endpoint.prompt_price_microdollars_per_million_tokens == 685_750
        assert endpoint.completion_price_microdollars_per_million_tokens == 1_529_750
        assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 137_150
    dated = next(row for row in rows if row["id"] == DATED)
    assert dated["context_length"] == 1_048_576
    assert dated["input_modalities"] == ["text", "image"]
    assert dated["endpoints"] == ["chat/completions", "responses"]


@pytest.mark.parametrize("description", [
    None, 1017, "", "DeepSeek V4.1 Flash", "DeepSeek V4.1 Flash (1101), newer model",
    "DeepSeek V4.1 Flash (1101), successor to 1017",
    "DeepSeek V4.1 Flash (1017)-experimental",
])
def test_missing_or_changed_revision_immediately_holds_existing_dated_route(
    monkeypatch, tmp_path: Path, catalog_row: dict, description: object,
) -> None:
    path = tmp_path / "tinfoil.json"
    path.write_text(json.dumps({"models": []}))
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [catalog_row]})
    tinfoil.write_provider_manifest(tinfoil.fetch())
    initial_rows = json.loads(path.read_text())["models"]
    _, initial_endpoints = build_manifest_rows(
        monkeypatch, tmp_path / "initial", "tinfoil", initial_rows,
    )
    catalog_row["description"] = description
    result = tinfoil.fetch()
    assert BASE in result.prices
    assert DATED not in result.prices
    assert DATED not in tinfoil._DISCOVERED_MANIFEST_ROWS
    tinfoil.write_provider_manifest(result)
    rows = json.loads(path.read_text())["models"]
    dated = next(row for row in rows if row["id"] == DATED)
    assert dated["routable"] is False
    assert dated["routable_reason"] == "upstream-revision-unconfirmed"
    _, endpoints = build_manifest_rows(monkeypatch, tmp_path / "catalog", "tinfoil", rows)
    assert f"{DATED}@tinfoil/prepaid" not in endpoints
    assert f"{BASE}@tinfoil/prepaid" in endpoints
    monkeypatch.setattr(
        catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path / "catalog" / "served_provider_models",
    )
    # A stale shared snapshot cannot revive the revision through either rail.
    stale = initial_endpoints[f"{DATED}@tinfoil/prepaid"]
    byok = replace(stale, id=f"{DATED}@tinfoil/byok", usage_type="BYOK")
    assert not catalog_ingest._filter_unserved_provider_endpoints(
        {stale.id: stale, byok.id: byok},
    )
    # Old authorizations need the exact dated identity, not the still-live
    # alias sharing its upstream id. Only the frozen settlement path may use it.
    held, delisted = {}, {}
    catalog_ingest._supplemental_provider_models_and_endpoints(held=held, delisted=delisted)
    assert not delisted and set(held) == {stale.id}
    assert held[stale.id][1].model_id == DATED


def test_the_held_revision_keeps_the_price_it_was_sold_at_for_requests_already_running(
    monkeypatch, tmp_path: Path, catalog_row: dict,
) -> None:
    """A request authorized before the hold that froze no price settles at the
    row's. That holds while the row is dated, which the refresh says of a row
    that the list no longer has, and not once a list names the revision again."""
    path = tmp_path / "tinfoil.json"
    path.write_text(json.dumps({"models": []}))
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    others = [{**catalog_row, "id": native, "description": native}
              for native in ("kimi-k3", "glm-5-1", "glm-5-3", "llama3-3-70b", "gemma4-31b")]
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [catalog_row, *others]})
    route = f"{DATED}@tinfoil/prepaid"

    def refreshed(price: str, description: str) -> tuple[dict, dict, dict, set[str]]:
        catalog_row.update(description=description, pricing={**catalog_row["pricing"], "inputTokenPricePer1M": price})
        tinfoil.write_provider_manifest(tinfoil.fetch())
        rows = json.loads(path.read_text())["models"]
        delisted: dict = {}
        held: dict = {}
        unlisted: set[str] = set()
        with monkeypatch.context() as patch:
            patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
            _, live = catalog_ingest._supplemental_provider_models_and_endpoints(
                delisted=delisted, held=held, unlisted=unlisted,
            )
        assert not delisted
        return next(row for row in rows if row["id"] == DATED), live, held, unlisted

    _, live, held, unlisted = refreshed("0.65", "DeepSeek V4.1 Flash (1017)")
    sold = live[route]
    assert not held and not unlisted
    # At once, and also when the list gives the undated model a new price.
    for price in ("0.65", "0.75", "0.75"):
        row, live, held, unlisted = refreshed(price, "DeepSeek V4.1 Flash (1214)")
        assert row["missing_since"] and route not in live and set(held) == unlisted == {route}
        assert (held[route][1].price_tiers, held[route][1].upstream_id) == (sold.price_tiers, sold.upstream_id)
    row, live, held, unlisted = refreshed("0.75", "DeepSeek V4.1 Flash (1017)")
    assert row["input_token_price_per_m"] == 750_000 and "missing_since" not in row
    # The hold stays until somebody lifts it, and only frozen prices settle on it.
    assert set(held) == {route} and not unlisted


@pytest.mark.parametrize("change", [
    {"id": "unrelated-model"},
    {"pricing": {}},
    {"pricing": {"inputTokenPricePer1M": "0.65", "outputTokenPricePer1M": "1.45", "requestPrice": 1}},
])
def test_revision_alias_requires_supported_priced_native_endpoint(
    monkeypatch, catalog_row: dict, change: dict,
) -> None:
    catalog_row.update(change)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [catalog_row]})
    assert DATED not in tinfoil.fetch().prices
    assert DATED not in tinfoil._DISCOVERED_MANIFEST_ROWS

@pytest.mark.parametrize("changed", [None, "deepseek-ai/DeepSeek-V4.1-Flash-1017"])
def test_1214_requires_distinct_native_id_and_revision(monkeypatch, tmp_path, catalog_row, changed):
    path = tmp_path / "tinfoil.json"
    path.write_text(json.dumps({"models": []}))
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    model = BASE + "-1214"
    native = NATIVE + "-1214"
    dedicated = {
        **catalog_row, "id": native, "name": "DeepSeek V4.1 Flash 1214",
        "description": "DeepSeek V4.1 Flash (1214)",
        "hugging_face_id": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
        "pricing": {**catalog_row["pricing"], "inputTokenPricePer1M": "0.60"},
    }
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [catalog_row, dedicated]})
    result = tinfoil.fetch()
    assert result.prices[BASE] == result.prices[DATED] != result.prices[model]
    tinfoil.write_provider_manifest(result)
    rows = json.loads(path.read_text())["models"]
    _, endpoints = build_manifest_rows(monkeypatch, tmp_path / "catalog", "tinfoil", rows)
    endpoint = endpoints[f"{model}@tinfoil/prepaid"]
    assert endpoint.upstream_id == native
    assert endpoint_confidential_compute(endpoint) and endpoint_e2ee(endpoint)
    assert endpoint.prompt_price_microdollars_per_million_tokens == 633_000
    assert endpoints[f"{DATED}@tinfoil/prepaid"].upstream_id == NATIVE
    dedicated["hugging_face_id"] = changed
    result = tinfoil.fetch()
    assert set(result.prices) == {BASE, DATED}
    tinfoil.write_provider_manifest(result)
    held = next(row for row in json.loads(path.read_text())["models"] if row["id"] == model)
    assert held["routable"] is False
    assert held["routable_reason"] == "upstream-revision-unconfirmed"
