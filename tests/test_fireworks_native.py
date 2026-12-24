import json
from datetime import timedelta

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.parsers import fireworks as parser
from scripts.pricing.providers import fireworks as fw
from tests.pinned_manifests import build_manifest_rows
from trusted_router import catalog_ingest, provider_lifecycle
from trusted_router.model_kinds import model_kind
from trusted_router.provider_contracts import (
    FIREWORKS_NATIVE_PROTOCOLS,
    provider_model_available_from_gateway_region,
)
from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid

GUIDE = (
    "Serverless usage of `qwen3-reranker-8b` is billed at $0.20 per million tokens.\n"
    "Serverless usage of `qwen3-embedding-8b` is billed at $0.10 per million tokens.\n"
)


def account_rows():
    return [
        {"id": native, "supports_chat": False if protocol == "decide" else True,
         "kind": "HF_BASE_MODEL" if protocol == "decide" else "EMBEDDING_MODEL",
         "context_length": 262144 if protocol == "decide" else 40960}
        for native, protocol in FIREWORKS_NATIVE_PROTOCOLS.values()
    ]


def test_no_invented_native_prices(monkeypatch):
    rows = account_rows()
    monkeypatch.setattr(fw, "fetch_html", lambda _: GUIDE+GUIDE)
    assert fw._native_protocol_rows(rows, None) == ({}, {})
    assert fw._native_protocol_rows([], ModelPrice(42_000, 0, prompt_cached_micro_per_m=8_400)) == ({}, {})
    assert fw._native_protocol_rows(rows, ModelPrice(42_000, 10, prompt_cached_micro_per_m=8_400)) == ({}, {})
    bad = [{**row, "kind": "HF_BASE_MODEL", "supports_chat": True} for row in rows]
    assert fw._native_protocol_rows(bad, ModelPrice(42_000, 0, prompt_cached_micro_per_m=8_400)) == ({}, {})


def test_refresh_protocols_and_gcp_eligibility(monkeypatch, tmp_path):
    # Fireworks takes all three native-protocol models off serverless on
    # 2027-01-19 (its December 23 notice). Build the catalog just before that
    # cutover so the refresh contract stays covered under every CI clock.
    before = provider_lifecycle.FIREWORKS_JANUARY_19_2027_RETIREMENT_AT - timedelta(minutes=1)
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: before)
    rid = "fireworks/rune"
    embedding = "qwen/qwen3-embedding-8b"
    linked = "| [Rune 26B-A4B](https://app.fireworks.ai/models/fireworks/rune) | $0.042 / $0.0084 / $0.00 | - |"
    parsed = parser.parse(linked)[rid]
    result = ProviderPricingResult(slug=fw.SLUG, source="api", prices={rid: ModelPrice(**parsed)})
    monkeypatch.setattr(fw, "_live_model_rows", account_rows)
    monkeypatch.setattr(fw, "fetch_html", lambda _: GUIDE)
    monkeypatch.setattr(fw, "fetch_provider", lambda **_: result)
    monkeypatch.setattr(fw, "MANIFEST_PATH", tmp_path/"fireworks.json")
    monkeypatch.setattr(fw, "UPSTREAM_ID_MAP", dict(fw.UPSTREAM_ID_MAP))
    monkeypatch.setattr(fw, "_DISCOVERED_MANIFEST_ROWS", {})
    fw.write_provider_manifest(fw.fetch())
    rows = json.loads(fw.MANIFEST_PATH.read_text())["models"]
    assert {r["id"] for r in rows} == set(FIREWORKS_NATIVE_PROTOCOLS)
    for r in rows:
        model = r["id"]
        native, protocol = FIREWORKS_NATIVE_PROTOCOLS[model]
        assert r["upstream_id"] == native and r["endpoints"] == [protocol]
        assert r["output_token_price_per_m"] == 0
        assert r["input_token_price_per_m"] == {"decide":42000, "embeddings":100000, "rerank":200000}[protocol]
        assert provider_model_available_from_gateway_region("fireworks", model, "us-central1")
        assert not provider_model_available_from_gateway_region("fireworks", model, "eu-west-1")
    models, eps = build_manifest_rows(monkeypatch, tmp_path/"build", fw.SLUG, rows)
    rune = eps[rid+"@fireworks/prepaid"]
    tier = rune.price_tiers[0]
    assert tier.completion_price_microdollars_per_million_tokens == 0
    assert 0 < tier.prompt_cached_price_microdollars_per_million_tokens < tier.prompt_price_microdollars_per_million_tokens
    assert models[rid].supports_decide and not models[rid].supports_chat
    assert model_kind(models[rid]) == "decision"
    assert embedding + "@fireworks/prepaid" in eps
    assert not any(ep.endswith("/byok") for ep in eps)
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    ranker = catalog_ingest._rerank_models()["fireworks/qwen3-reranker-8b"]
    assert ranker.supports_rerank and not ranker.supports_chat and not ranker.byok_available
    assert model_kind(ranker) == "other"
    row = next(r for r in rows if r["id"] == rid)
    assert decision_manifest_price_is_valid(row)
    for bad in ({"upstream_id": "wrong"}, {"cached_input_token_price_per_m": -1}, {"cached_input_token_price_per_m": 50000}, {"model_type": "chat"}):
        assert not decision_manifest_price_is_valid({**row, **bad})
