"""Provider discovery is not a listing, credential grant, or privacy claim."""
from __future__ import annotations

import json

import httpx
import pytest

from scripts.pricing import base, intake
from scripts.pricing.providers._metered_chat import verified_stream
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, PROVIDERS
from trusted_router.catalog_privacy import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_NO_STORE,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    endpoint_meets_privacy_requirement,
    endpoint_privacy_tier,
)
from trusted_router.provider_contracts import (
    OPEN_CHAT_EDITIONS,
    open_edition_model,
    provider_model_available_from_gateway_region,
    provider_model_operator_held,
)
from trusted_router.request_capabilities import endpoint_capabilities

HEABSY = """
Prices are per million tokens
<table><thead><tr><th>Model Served by ZDR Context Input Cached Output Limit Capabilities</th></tr></thead>
<tr><td><a href="/models/new-id">Unrelated display name</a></td>
<td>Heabsy · EEA</td><td>yes</td><td>1M</td>
<td>$0.37</td><td>$0.025</td><td>$1.5</td><td>4M</td><td>Tools</td></tr></table>
"""
LEBREL = """
<table><caption>Rates per million tokens</caption>
<tr><th>lebrel/deepseek-v4.1-flash-uncensored</th><td>now $0.13</td><td>Online</td></tr>
<tr><td colspan="5">Filling up now</td></tr>
<tr><td colspan="5">list price: $0.33 in, $0.01 cached, $1.32 out.</td></tr></table>
"""


@pytest.mark.parametrize("slug", sorted(intake.CATALOGS))
def test_full_discovery_never_publishes_or_posts(slug, monkeypatch):
    seen = []
    monkeypatch.setenv(f"{slug.upper()}_API_KEY", "fixture")
    pages = {intake.LEBREL: LEBREL, intake.HEABSY: HEABSY}

    def serve(request):
        assert request.method == "GET"
        if str(request.url) in pages:
            assert "authorization" not in request.headers
            return httpx.Response(200, text=pages[str(request.url)])
        seen.append(request)
        assert str(request.url).split("?")[0] == intake.CATALOGS[slug]
        assert request.headers.get("authorization") == (
            None if slug in {"openuncensored", "lebrel"} else "Bearer fixture"
        )
        native = "new-id" if len(seen) == 2 else "first"
        row = dict(id=native, object="model", owned_by=slug, providers=[],
                   abliterated=True, lebrel={"kind": "edition"})
        if slug == "refuseless":
            row["pricing"] = dict(currency="USD", input_per_m=0.1,
                                  cached_input_per_m=0.02, output_per_m=0.6)
        return httpx.Response(200, json={"data": [row], "next_cursor": "two" if len(seen) == 1 else None})

    monkeypatch.setattr(base, "_provider_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(serve)))
    from scripts.pricing.providers._open_edition import discover

    rows = discover(slug, "fixture")
    assert len(seen) == 2 and seen[1].url.params["cursor"] == "two"
    assert [r.native_id for r in rows] == ["first", "new-id"]
    assert all(r.hold for r in rows)
    if slug == "refuseless":
        assert rows[1].rates == intake.Rates(100_000, 20_000, 600_000)
    if slug == "heabsy":
        assert rows[1].rates == intake.Rates(370_000, 25_000, 1_500_000)
    if slug == "lebrel":
        assert rows[1].rates is None


@pytest.mark.parametrize("bad", [None, 0, -1, True, 1.2345678, "NaN", "1.3e2"])
def test_invalid_input_usd(bad):
    with pytest.raises(ValueError):
        intake._rates(bad, 0, 1)


def test_public_cards_do_not_hide_changed_api_contract_or_guess_aliases():
    table = intake._heabsy_table(HEABSY)
    rows = [{"id": "new-id", "pricing": None}, {"id": "vendor/new-id"}]
    assert [r.hold for r in intake._published(rows, table, intake.HEABSY)] == ["new-api-tariff", "no-exact-price"]
    with pytest.raises(ValueError):
        intake._rows({"data": [{"id": "x", "object": "model"}] * 2})


def test_self_hosted_rate_never_uses_router_summary(monkeypatch):
    host = dict(name="openuncensored", configured=True, status="online", supports_streaming=True)
    row = dict(id="test", available=True, modality="text", pricing={"prompt": "0"}, providers=[host])
    price = dict(known=True, input_per_mtok=0.33, output_per_mtok=1.32, cache_read_per_mtok=0.015)

    def detail(url, **kwargs):
        assert url == intake.OU + "/test" and kwargs == {"whole": True, "follow_redirects": False}
        return dict(row, providers=[dict(host, pricing=price)])

    monkeypatch.setattr(intake, "fetch_json", detail)
    assert next(intake._openuncensored([row])).rates == intake.Rates(330_000, 15_000, 1_320_000)
    price["cache_read_per_mtok"] = None
    assert next(intake._openuncensored([row])).rates is None
    host["name"] = "other"
    assert next(intake._openuncensored([row])).hold == "no-direct-chat"


def test_no_implicit_lebrel_eligibility(monkeypatch):
    monkeypatch.setattr(intake, "fetch_html", lambda _: LEBREL)
    edition = {"id": intake.EDITION, "owned_by": "lebrel", "lebrel": {"kind": "edition"}}
    third_party = dict(edition, lebrel={"family": "deepseek"})
    own, routed = intake._lebrel([edition, third_party])
    assert own.hold == "standard-list-only" and own.rates == intake.Rates(330_000, 10_000, 1_320_000)
    assert routed.hold == "third-party" and routed.rates is None
    monkeypatch.setattr(intake, "fetch_html", lambda _: LEBREL.replace("Online", "Paused"))
    assert next(intake._lebrel([edition])).rates is None


@pytest.mark.parametrize("slug", sorted(intake.CATALOGS))
def test_open_edition_is_exact_managed_gcp_text_only(slug):
    provider = PROVIDERS[slug]
    native = OPEN_CHAT_EDITIONS[slug]
    model = open_edition_model(slug)
    endpoint_id = f"{model}@{slug}/prepaid"
    assert {k for k, ep in MODEL_ENDPOINTS.items() if ep.provider == slug} == {endpoint_id}
    ep = MODEL_ENDPOINTS[endpoint_id]
    assert provider.supports_prepaid and not provider.supports_byok
    assert ep.upstream_id == native and ep.usage_type == "Credits"
    assert ep.input_modalities == MODELS[model].output_modalities == ("text",)
    assert endpoint_privacy_tier(ep) == PRIVACY_TIER_STANDARD
    for floor in (PRIVACY_TIER_NO_STORE, PRIVACY_TIER_ZERO_RETENTION,
                  PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED):
        assert not endpoint_meets_privacy_requirement(ep, floor)
    caps = endpoint_capabilities(MODELS[model], ep)
    assert not any(caps[name] for name in ("tools", "vision", "confidential"))
    for region in ("us-central1", "us-east4", "us-west1", "europe-west4"):
        assert provider_model_available_from_gateway_region(slug, model, region)
    for region in ("", "eu-west-1", "eu-west-3", "uaenorth", "australiaeast"):
        assert not provider_model_available_from_gateway_region(slug, model, region)
    assert not provider_model_operator_held(slug, model, native)
    assert provider_model_operator_held(slug, model, "another-version")
    assert provider_model_operator_held(slug, "another/edition", native)


def test_lebrel_incremental_usage_still_requires_exact_final_counts():
    def event(n, choices, model=intake.EDITION):
        usage = dict(prompt_tokens=36, completion_tokens=n, total_tokens=36 + n)
        return "data: " + json.dumps(dict(model=model, choices=choices, usage=usage))

    start = event(0, [{"delta": {"role": "assistant"}}])
    body = event(4, [{"delta": {"content": "PONG"}}])
    stop = event(4, [{"delta": {}, "finish_reason": "stop"}])
    done = "data: [DONE]"

    def valid(events):
        return verified_stream(events, intake.EDITION, exact_edition=True, incremental=True)

    assert valid([start, body, stop, done])
    assert not verified_stream([start, body, stop, done], intake.EDITION)
    assert not valid([start, body, stop, event(3, []), done])
    assert not valid([start, body, stop, event(4, [], "other"), done])
    assert not valid([start, body, stop])
    assert not valid([start, body, done])
    assert not valid([start, event(0, [{"delta": {"content": "PONG"}, "finish_reason": "stop"}]), done])


@pytest.mark.parametrize("canary_passes", [True, False])
def test_refresh_holds_even_priced_siblings_and_requires_a_live_check(monkeypatch, tmp_path, canary_passes):
    from scripts.pricing.providers import _direct_openai, _open_edition

    slug = "refuseless"
    native = OPEN_CHAT_EDITIONS[slug]
    model = open_edition_model(slug)
    tariff = dict(currency="USD", input_per_m=0.12, cached_input_per_m=0.025, output_per_m=0.5)
    rows = [dict(id=name, owned_by=slug, object="model", abliterated=True, context_length=1048576,
                 max_output_tokens=131072, pricing=tariff) for name in (native, "new-chat")]
    checked = []
    monkeypatch.setenv("REFUSELESS_API_KEY", "fixture")
    monkeypatch.setattr(_open_edition, "inventory", lambda slug, key: rows)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)

    def meter(url, key, native_id, limit):
        checked.append(native_id)
        return canary_passes

    monkeypatch.setattr(_open_edition, "_stream", meter)
    adapter = _open_edition.OpenEditionCatalog(slug, "GLM", 1048576, 131072, tmp_path / "fixture.json")
    result = adapter.fetch()
    assert checked == [native]
    assert set(result.prices) == {model}
    assert result.prices[model] == base.ModelPrice(120_000, 500_000, prompt_cached_micro_per_m=25_000)
    assert adapter.discovered_rows[model]["routable"] is canary_passes
    sibling = adapter.discovered_rows["refuseless/new-chat"]
    assert not sibling["routable"] and sibling["routable_reason"] == "awaiting-gateway-support"
    tariff["currency"] = "EUR"
    with pytest.raises(ValueError, match="rate unavailable"):
        adapter.fetch()
    assert checked == [native]
