from __future__ import annotations

import json

import pytest

from scripts.pricing.providers import general_reasoning as gr
from trusted_router.provider_contracts import (
    RELIC_MODEL,
    RELIC_NATIVE,
    provider_model_available_from_gateway_region,
    provider_model_operator_held,
)

RELEASE = """<p>Today GR is releasing <strong>Relic-Y2K-20B-Chat</strong>.
Use the <a>GR API</a> for $0.10 per million input tokens and $0.30 per million output tokens.</p>"""
RELIC = {"object": "model", "id": RELIC_NATIVE, "owned_by": "chaty2k", "created": 0}


def test_public_discovery_holds_unknown_and_refreshes_relic(monkeypatch, tmp_path):
    def inventory(url, **kwargs):
        assert url == "https://api.gr.inc/v1/models"
        assert kwargs == {"follow_redirects": False}
        return {"data": [RELIC, {**RELIC, "id": "future-model"}]}

    monkeypatch.setattr(gr, "fetch_catalog_json", inventory)
    monkeypatch.setattr(gr, "fetch_html", lambda url: RELEASE if url == gr.PRICING_URL else "")
    monkeypatch.setattr(gr, "MANIFEST_PATH", tmp_path / "general-reasoning.json")
    monkeypatch.setattr(gr, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(gr, "UPSTREAM_ID_MAP", {})
    result = gr.fetch()
    assert set(result.prices) == {RELIC_MODEL}
    gr.write_provider_manifest(result)
    raw = json.loads(gr.MANIFEST_PATH.read_text())
    assert raw["pricing_source"] == gr.PRICING_URL
    rows = {row["id"]: row for row in raw["models"]}
    new = rows["general-reasoning/future-model"]
    assert new["routable"] is False and "input_token_price_per_m" not in new
    assert provider_model_operator_held(gr.SLUG, new["id"], new["upstream_id"])
    assert provider_model_operator_held(gr.SLUG, RELIC_MODEL, new["upstream_id"])
    row = rows[RELIC_MODEL]
    assert row["input_token_price_per_m"] == 100_000 and row["output_token_price_per_m"] == 300_000
    assert "cached_input_token_price_per_m" not in row
    assert row["upstream_id"] == RELIC_NATIVE and row["routable"] is True


@pytest.mark.parametrize("data", [
    [], [RELIC, RELIC], [{**RELIC, "owned_by": "other"}],
    [{**RELIC, "pricing": {"prompt": 0}}], [{**RELIC, "cache_price": 1}],
])
def test_no_price_override_or_model_substitution(data, monkeypatch):
    monkeypatch.setattr(gr, "fetch_catalog_json", lambda *_a, **_kw: {"data": data})
    monkeypatch.setattr(gr, "fetch_html", lambda _: RELEASE)
    monkeypatch.setattr(gr, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(gr, "UPSTREAM_ID_MAP", {})
    with pytest.raises(ValueError):
        gr.fetch()
    assert not gr.UPSTREAM_ID_MAP


@pytest.mark.parametrize("page", ["", RELEASE * 2, RELEASE.replace("0.30", "0.40"), RELEASE.replace("Y2K", "future")])
def test_release_tariff_requires_exact_model_and_rates(page):
    with pytest.raises(ValueError):
        gr._release_price(page)


def test_general_reasoning_credits_open_only(client):
    from trusted_router import catalog_privacy as privacy
    from trusted_router.catalog_registry import MODEL_ENDPOINTS, PROVIDERS

    route = f"{RELIC_MODEL}@general-reasoning/prepaid"
    assert {ep.id for ep in MODEL_ENDPOINTS.values() if ep.provider == gr.SLUG} == {route}
    ep = MODEL_ENDPOINTS[route]
    assert ep.upstream_id == RELIC_NATIVE and ep.usage_type == "Credits" and ep.catalog_valid_until
    assert ep.supported_parameters == ("max_tokens",)
    assert not PROVIDERS[gr.SLUG].supports_byok
    assert privacy.endpoint_privacy_tier(ep) == privacy.PRIVACY_TIER_STANDARD
    for floor in (privacy.PRIVACY_TIER_ZERO_RETENTION, privacy.PRIVACY_TIER_CONFIDENTIAL, privacy.PRIVACY_TIER_TRUSTED):
        assert not privacy.endpoint_meets_privacy_requirement(ep, floor)
    for region in ("us-central1", "us-east4", "europe-west4", "us-west1"):
        assert provider_model_available_from_gateway_region(gr.SLUG, RELIC_MODEL, region)
    for region in ("", "eu-west-1", "eu-west-3", "uaenorth"):
        assert not provider_model_available_from_gateway_region(gr.SLUG, RELIC_MODEL, region)
    assert client.get(f"/v1/models/{RELIC_MODEL}/endpoints").json()["data"]
    assert client.get(f"/models/{RELIC_MODEL}").status_code == 200
    assert client.get("/providers/general-reasoning").status_code == 200
