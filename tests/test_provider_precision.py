from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest

from tests.fixture_routes import bypass_catalog_caches
from tests.provider_holds import assert_provider_still_serves, committed_row
from trusted_router import provider_precision
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, model_to_openrouter_shape
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.dashboard import public_model_detail_html
from trusted_router.provider_contracts import provider_route_reviewed_hold
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_precision import (
    ProviderPrecision,
    endpoint_precision,
    endpoint_precision_metadata,
    endpoint_quantization,
)


def _endpoint(provider: str, model_id: str):
    return next((e for e in MODEL_ENDPOINTS.values()
                 if e.provider == provider and e.model_id == model_id and e.usage_type == "Credits"),
                None)


def _records():
    return [ProviderPrecision.from_dict(row)
            for row in json.loads(provider_precision._SNAPSHOT.read_text())
            if row.get("evidence_type", "published_serving_config") == "published_serving_config"]


def _reviewed_endpoint(provider: str, model_id: str) -> ModelEndpoint:
    """The prepaid route a reviewed record describes. Precision is a rule of the
    exact provider, model and upstream ID, whatever the provider lists today."""
    record = next(r for r in _records() if (r.provider, r.model_id) == (provider, model_id))
    return ModelEndpoint(id=f"{model_id}@{provider}/prepaid", model_id=model_id, provider=provider,
                         usage_type="Credits", upstream_id=record.upstream_id)


def _serve_reviewed_routes(monkeypatch, model_id: str) -> None:
    """Serve every reviewed route of the model, and a route nobody reviewed (Z.AI's)."""
    if model_id not in MODELS:
        monkeypatch.setitem(MODELS, model_id, Model(id=model_id, name=model_id, provider="zai",
                                                     context_length=131_072))
    routes = [_reviewed_endpoint(r.provider, model_id) for r in _records() if r.model_id == model_id]
    routes.append(ModelEndpoint(id=f"{model_id}@zai/prepaid", model_id=model_id, provider="zai",
                                usage_type="Credits", upstream_id=model_id.removeprefix("z-ai/")))
    for route in routes:
        monkeypatch.setitem(MODEL_ENDPOINTS, route.id, route)
    bypass_catalog_caches(monkeypatch)


@pytest.mark.live_catalog
@pytest.mark.parametrize("record", _records(), ids=lambda r: f"{r.provider}/{r.model_id}")
def test_a_reviewed_route_on_sale_carries_the_reviewed_upstream_id(record) -> None:
    # One its provider no longer lists is simply not in the catalog.
    endpoint = _endpoint(record.provider, record.model_id)
    if endpoint is not None:
        assert endpoint.upstream_id == record.upstream_id
        assert endpoint_precision(endpoint) == record


@pytest.mark.parametrize("record", _records(), ids=lambda r: f"{r.provider}/{r.model_id}")
def test_reviewed_precision_is_exact_and_has_pinned_sources(record) -> None:
    assert endpoint_precision(_reviewed_endpoint(record.provider, record.model_id)) == record
    assert record.reviewed_on >= date(2026, 9, 27)
    assert record.runtime_verified is False
    assert record.evidence_type == "published_serving_config"
    assert record.quantization in record.weight_formats
    assert record.notes
    assert any(record.model_revision in source.url and "/config.json" in source.url
               for source in record.sources)
    assert any("github.com" in source.url or "api.chutes.ai/chutes/code/" in source.url
               for source in record.sources)
    if record.provider == "chutes":
        assert record.sources[0].sha256


# A provider can put other weights behind a name. The refresh then holds the
# dated route that shared the name, and the report below stays red until a
# person has corrected the precision records and added the route here.
# Tinfoil's undated name went from 1017 to 1214 on 2026-12-28.
_MOVED_TO_OTHER_WEIGHTS = {("tinfoil", "deepseek/deepseek-v4.1-flash-1017")}


@pytest.mark.provider_health
@pytest.mark.parametrize("record", _records(), ids=lambda r: f"{r.provider}/{r.model_id}")
def test_reviewed_route_is_still_served(record) -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    if provider_route_reviewed_hold(record.provider, record.model_id, record.upstream_id):
        pytest.skip(f"{record.provider}/{record.model_id} is on a reviewed hold")
    # A route past its scheduled retirement (Tinfoil's kimi-k3 on 2026-11-12)
    # must be gone; the reviewed record stays as the history of what it served.
    if provider_model_retired(record.provider, record.model_id, record.upstream_id):
        assert _endpoint(record.provider, record.model_id) is None
    elif (record.provider, record.model_id) in _MOVED_TO_OTHER_WEIGHTS:
        row = committed_row(record.provider, record.model_id)
        assert row and row.get("routable") is False
        assert row.get("routable_reason") == "upstream-revision-unconfirmed"
        assert _endpoint(record.provider, record.model_id) is None
    else:
        assert_provider_still_serves(record.model_id, record.provider)


def test_provider_and_weight_precision_are_not_inferred_from_model_name_or_tee() -> None:
    endpoint = _reviewed_endpoint("tinfoil", "z-ai/glm-5.3")
    assert endpoint_precision(endpoint) is not None
    for changed in (replace(endpoint, provider="phala"),
                    replace(endpoint, model_id="z-ai/unreviewed"),
                    replace(endpoint, upstream_id="glm-5-3-new"),
                    replace(endpoint, upstream_id=None)):
        assert endpoint_precision(changed) is None
        assert endpoint_precision_metadata(changed) is None
        assert endpoint_quantization(changed) is None


def test_same_model_can_have_different_weights_and_cache_formats() -> None:
    private = endpoint_precision_metadata(_reviewed_endpoint("privatemode", "z-ai/glm-5.3-flash"))
    near = endpoint_precision_metadata(_reviewed_endpoint("near-ai", "z-ai/glm-5.3-flash"))
    assert private["weight_formats"] == ["fp8"]
    assert private["quantization"] == "fp8"
    assert near["quantization"] == "int4"
    assert near["weight_formats"] == ["int4", "fp8"]
    assert near["label"] == "W4AFP8 (INT4 + FP8)"
    assert near["model_repository"] == "graphistry/GLM-5.3-Flash-W4AFP8"
    assert near["model_revision"] == "99f1fa70408c52b007d4fd69e02e5a522422e755"
    assert near["reviewed_on"] == "2026-12-19"
    assert "glm-5.3-flash-vllm-pd2x2.yaml" in near["sources"][0]["url"]
    assert near["sources"][0]["sha256"] == "41e6a743c1632eedd51f509f64cd35d84079bf77468f5662bb7fff5d80548869"
    assert near["kv_cache_dtype"] is None
    assert private["kv_cache_dtype"] == "fp8"
    assert len({r["model_revision"] for r in (private, near)}) == 2
    # Tinfoil's GLM 5.3 NVFP4 weights differ from Privatemode's NVFP4 + FP8.
    tinfoil_glm = endpoint_precision_metadata(_reviewed_endpoint("tinfoil", "z-ai/glm-5.3"))
    private_glm = endpoint_precision_metadata(_reviewed_endpoint("privatemode", "z-ai/glm-5.3"))
    assert tinfoil_glm["label"] == "NVFP4"
    assert private_glm["label"] == "NVFP4 + FP8"
    assert tinfoil_glm["model_revision"] != private_glm["model_revision"]


def test_mixed_experts_and_nested_text_quantization_are_preserved() -> None:
    ds = endpoint_precision_metadata(_reviewed_endpoint("tinfoil", "deepseek/deepseek-v4.1-flash"))
    assert ds["label"] == "FP8 + FP4 experts"
    assert ds["weight_formats"] == ["fp8", "fp4"]
    assert ds["kv_cache_dtype"] == "fp8_ds_mla"
    # One deployment answers both of Tinfoil's names.
    dated = "deepseek/deepseek-v4.1-flash-1214"
    undated = _reviewed_endpoint("tinfoil", "deepseek/deepseek-v4.1-flash")
    ds_1214 = endpoint_precision_metadata(replace(undated, model_id=dated, upstream_id="deepseek-v4-1-flash-1214"))
    for record in (ds, ds_1214):
        assert record["model_repository"] == "deepseek-ai/DeepSeek-V4.1-Flash-1214"
        assert record["model_revision"] == "1589ebaad349c28fa53ee02584ff0b48c1728522"
        assert record["weight_formats"] == ["fp8", "fp4"] and record["reviewed_on"] == "2026-12-29"
    kimi = endpoint_precision_metadata(_reviewed_endpoint("chutes", "moonshotai/kimi-k2.6"))
    assert kimi["quantization"] == "int4"
    assert "excluded" in kimi["notes"]
    k3 = endpoint_precision_metadata(_reviewed_endpoint("tinfoil", "moonshotai/kimi-k3"))
    assert k3["quantization"] == "mxfp4"
    assert k3["kv_cache_dtype"] == "fp8"


def test_privatemode_v160_pins_nvidia_glm_mixed_precision() -> None:
    record = endpoint_precision_metadata(_reviewed_endpoint("privatemode", "z-ai/glm-5.3"))
    assert record["model_repository"] == "nvidia/GLM-5.3-NVFP4"
    assert record["model_revision"] == "e3b8f9f2fad29727dfa95e766c5cac18ea1414bf"
    assert record["weight_formats"] == ["nvfp4", "fp8"]
    assert record["label"] == "NVFP4 + FP8"
    assert record["kv_cache_dtype"] == "fp8_e4m3"
    assert record["reviewed_on"] == "2026-10-22"
    assert record["runtime_verified"] is False
    assert all("317d813671769c16238b8e93245e5e2e06060a92" in source["url"]
               for source in record["sources"][:2])


def test_metadata_is_a_copy_and_lookup_has_no_io_after_first_load(monkeypatch) -> None:
    provider_precision._precision_index.cache_clear()
    endpoint = _reviewed_endpoint("tinfoil", "openai/gpt-oss-120b")
    first = endpoint_precision_metadata(endpoint)
    first["sources"][0]["url"] = "changed"
    first["weight_formats"].append("fp32")
    with monkeypatch.context() as patch:
        def fail_read(*args, **kwargs):
            raise AssertionError("Unexpected repeat file read")
        patch.setattr(type(provider_precision._SNAPSHOT), "read_text", fail_read)
        second = endpoint_precision_metadata(endpoint)
    assert second["sources"][0]["url"] != "changed"
    assert second["weight_formats"] == ["mxfp4"]


@pytest.mark.parametrize("payload", ["broken JSON", "null", "{}", "[{}]", "[]"])
def test_invalid_or_empty_snapshot_cannot_take_down_catalog(tmp_path, monkeypatch, payload) -> None:
    path = tmp_path / "precision.json"
    path.write_text(payload)
    endpoint = _reviewed_endpoint("tinfoil", "z-ai/glm-5.3")
    provider_precision._precision_index.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(provider_precision, "_SNAPSHOT", path)
            assert endpoint_precision(endpoint) is None
    finally:
        provider_precision._precision_index.cache_clear()


def test_duplicate_routes_fail_closed(tmp_path, monkeypatch) -> None:
    row = next(row for row in json.loads(provider_precision._SNAPSHOT.read_text())
               if row.get("evidence_type", "published_serving_config") == "published_serving_config")
    path = tmp_path / "duplicate.json"
    path.write_text(json.dumps([row, row]))
    provider_precision._precision_index.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(provider_precision, "_SNAPSHOT", path)
            assert provider_precision._precision_index() == {}
    finally:
        provider_precision._precision_index.cache_clear()


@pytest.mark.parametrize("change", [
    {"weight_formats": "fp8"}, {"weight_formats": []}, {"quantization": "unknown"},
    {"runtime_verified": True}, {"model_revision": "main"},
    {"sources": [{"title": "Source", "url": "http://example.com"}]},
    {"evidence_type": "attested"},
])
def test_invalid_evidence_cannot_be_published(change) -> None:
    row = next(row for row in json.loads(provider_precision._SNAPSHOT.read_text())
               if row.get("evidence_type", "published_serving_config") == "published_serving_config")
    with pytest.raises((TypeError, ValueError)):
        ProviderPrecision.from_dict({**row, **change})


def test_missing_snapshot_fails_closed(tmp_path, monkeypatch) -> None:
    provider_precision._precision_index.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(provider_precision, "_SNAPSHOT", tmp_path / "missing.json")
            assert provider_precision._precision_index() == {}
    finally:
        provider_precision._precision_index.cache_clear()


@pytest.mark.parametrize(("provider", "quantization"), [("privatemode", "fp8"), ("near-ai", "int4")])
def test_catalog_and_endpoint_api_expose_same_reviewed_metadata(
    client, monkeypatch, provider, quantization,
) -> None:
    _serve_reviewed_routes(monkeypatch, "z-ai/glm-5.3-flash")
    endpoint = _reviewed_endpoint(provider, "z-ai/glm-5.3-flash")
    model = model_to_openrouter_shape(MODELS[endpoint.model_id])
    catalog_row = next(e for e in model["trustedrouter"]["endpoints"] if e["id"] == endpoint.id)
    response = client.get(f"/v1/models/{endpoint.model_id}/endpoints")
    assert response.status_code == 200
    row = next(e for e in response.json()["data"] if e["endpoint_id"] == endpoint.id)
    assert row["quantization"] == catalog_row["quantization"] == quantization
    assert row["trustedrouter"]["precision"] == catalog_row["precision"]
    assert catalog_row["precision"]["runtime_verified"] is False
    unknown = next(e for e in model["trustedrouter"]["endpoints"] if e["provider"] == "zai")
    assert unknown["quantization"] is None
    assert unknown["precision"] is None


def test_model_page_exposes_reviewed_sources_without_claiming_runtime_proof(
    test_settings: Settings, monkeypatch,
) -> None:
    _serve_reviewed_routes(monkeypatch, "z-ai/glm-5.3-flash")
    html = public_model_detail_html(test_settings, "z-ai/glm-5.3-flash")
    assert html is not None
    for text in ("Weight format", "Unknown", "Pinned weight configuration",
                 "Per-request precision is not verified", "KV cache: unspecified", "2026-10-22",
                 "W4AFP8 (INT4 + FP8)", "2026-12-19", "glm-5.3-flash-vllm-pd2x2.yaml",
                 "The serving command selects KV cache precision automatically."):
        assert text in html
    assert "04c4e9e95c5da8862dced7e5056455116f83a7e0" in html


def test_routing_documentation_distinguishes_metadata_from_filtering(client) -> None:
    response = client.get("/docs/provider-routing")
    assert response.status_code == 200
    assert "filtering by it is not implemented" in response.text
    assert "runtime_verified" in response.text


def test_featherless_declaration_is_exact_route_only_and_not_weight_verification(
    client, test_settings, monkeypatch, tmp_path,
):
    from tests.pinned_manifests import serve_committed_route

    model_id = "minimax/minimax-m3.1-flash"
    # Featherless's committed row carries the declaration, whether or not the
    # hourly refresh has the route down this hour.
    serve_committed_route(monkeypatch, tmp_path, f"{model_id}@featherless/prepaid")
    endpoint = _endpoint("featherless", model_id)
    assert endpoint is not None
    precision = endpoint_precision_metadata(endpoint)
    assert precision["quantization"] == "fp4"
    assert precision["evidence_type"] == "provider_declaration"
    assert precision["runtime_verified"] is False
    assert precision["model_repository"] is precision["model_revision"] is None
    assert precision["kv_cache_dtype"] is None
    assert "FP8" in precision["notes"]  # Preserve the conflicting generic model-page evidence.
    for changed in (replace(endpoint, provider="novita"),
                    replace(endpoint, upstream_id="MiniMaxAI/MiniMax-M3")):
        assert endpoint_precision_metadata(changed) is None
    precision["sources"][0]["url"] = "changed"
    assert endpoint_precision_metadata(endpoint)["sources"][0]["url"].startswith("https://featherless.ai/")
    shape = model_to_openrouter_shape(MODELS[model_id])
    catalog_row = next(row for row in shape["trustedrouter"]["endpoints"] if row["id"] == endpoint.id)
    response = client.get(f"/v1/models/{model_id}/endpoints")
    assert response.status_code == 200
    row = next(row for row in response.json()["data"] if row["endpoint_id"] == endpoint.id)
    assert row["quantization"] == catalog_row["quantization"] == "fp4"
    assert row["trustedrouter"]["precision"] == catalog_row["precision"]
    assert row["context_length"] == 262_144
    assert row["trustedrouter"]["capabilities"]["vision"] is True
    html = public_model_detail_html(test_settings, model_id)
    assert "FP4 (provider-declared)" in html
    assert "Provider declaration, reviewed 2026-10-26" in html
    assert "Per-request precision is not verified" in html


@pytest.mark.parametrize("change", [
    {"sources": []}, {"sources": [{"title": "Source", "url": "http://featherless.ai"}]},
    {"model_repository": "MiniMaxAI/MiniMax-M3.1-Flash"}, {"model_revision": "a" * 40},
    {"evidence_type": "published_serving_config"}, {"runtime_verified": True},
])
def test_provider_declaration_cannot_imply_reviewed_pins_or_runtime_proof(change):
    row = next(row for row in json.loads(provider_precision._SNAPSHOT.read_text())
               if row.get("evidence_type") == "provider_declaration")
    with pytest.raises((ValueError, TypeError)):
        ProviderPrecision.from_dict({**row, **change})
