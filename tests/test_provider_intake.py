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
    assert endpoint_id in MODEL_ENDPOINTS
    assert MODEL_ENDPOINTS[endpoint_id].upstream_id == native
    assert provider.supports_prepaid and not provider.supports_byok
    for ep in MODEL_ENDPOINTS.values():
        if ep.provider == slug:
            _check_open_edition(slug, ep.model_id, ep.upstream_id)


def _check_open_edition(slug, model, native):
    endpoint_id = f"{model}@{slug}/prepaid"
    ep = MODEL_ENDPOINTS[endpoint_id]
    assert ep.upstream_id == native and ep.usage_type == "Credits"
    assert ep.input_modalities == MODELS[model].output_modalities == ("text",)
    assert endpoint_privacy_tier(ep) == PRIVACY_TIER_STANDARD
    for floor in (PRIVACY_TIER_NO_STORE, PRIVACY_TIER_ZERO_RETENTION,
                  PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED):
        assert not endpoint_meets_privacy_requirement(ep, floor)
    caps = endpoint_capabilities(MODELS[model], ep)
    assert not any(caps[name] for name in ("vision", "confidential"))
    if slug == "openuncensored" and native in {
        "nemochonk-nano-95b-a7b-uncensored", "nemochonk-nano-95b-a7b-uncensored-thinking",
    }:
        assert caps["tools"] == ("tools" in ep.supported_parameters)
        assert caps["tools"] == ("tool_choice" in ep.supported_parameters)
    else:
        assert not caps["tools"]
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
def test_refresh_adds_priced_siblings_only_after_live_checks(monkeypatch, tmp_path, canary_passes):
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
    assert sorted(checked) == sorted([native, "new-chat"])
    assert set(result.prices) == {model, "refuseless/new-chat"}
    assert result.prices[model] == base.ModelPrice(120_000, 500_000, prompt_cached_micro_per_m=25_000)
    assert adapter.discovered_rows[model]["routable"] is canary_passes
    sibling = adapter.discovered_rows["refuseless/new-chat"]
    assert sibling["routable"] is canary_passes
    tariff["currency"] = "EUR"
    with pytest.raises(ValueError, match="rate unavailable"):
        adapter.fetch()
    assert sorted(checked) == sorted([native, "new-chat"])


def test_lebrel_new_edition_requires_own_id_and_matching_flat_tariff(monkeypatch):
    native = "lebrel/new-edition"
    rates = dict(currencyUnit="microusd", tokenDenominator=1_000_000, version="router-v3")
    for field, amount in [("input", 330_000), ("cachedInput", 10_000), ("output", 1_320_000)]:
        rates[field + "MicrousdPerMillionTokens"] = amount
        rates["long" + field[0].upper() + field[1:] + "MicrousdPerMillionTokens"] = amount
    card = dict(modelId=native, displayName="Example", selectable=True, availability="online",
                pricing=rates, context=dict(servedMaxTokens=65536, servedOutputTokens=8192))
    item = dict(id=native, owned_by="lebrel", lebrel={"kind": "edition"})

    def page(_):
        data = {"trafficOpen": True, "routes": [], "editions": [card]}
        tree = [None] * 3 + [{"children": [None] * 3 + [{"initialCatalog": data}]}]
        return LEBREL.replace(intake.EDITION, native) + "<script>self.rsc.push(" + json.dumps("1:" + json.dumps(tree)) + ")</script>"

    monkeypatch.setattr(intake, "fetch_html", page)
    candidate = next(intake._lebrel([item]))
    assert (candidate.context, candidate.output, candidate.rates) == (65536, 8192, intake.Rates(330000, 10000, 1320000))
    rates["peakSchedule"] = {}
    assert next(intake._lebrel([item])).rates is None
    del rates["peakSchedule"]
    rates["inputMicrousdPerMillionTokens"] += 1
    assert next(intake._lebrel([item])).rates is None
    assert not open_edition_model("lebrel", "qwen/new-edition")
    assert provider_model_operator_held("lebrel", "lebrel/qwen--new-edition", "qwen/new-edition")


@pytest.mark.parametrize("host_tools", [True, False, None, "true"])
def test_openuncensored_function_editions_follow_own_host_detail(tmp_path, monkeypatch, host_tools):
    from scripts.pricing.providers import _direct_openai, _open_edition

    slug = "openuncensored"
    base_id = "nemochonk-nano-95b-a7b-uncensored"
    host = dict(name=slug, configured=True, status="online")
    rows = [
        dict(id=name, object="model", available=True, modality="text", input_modalities=["text"],
             context_length=1000000, base_model="deepseek-ai/DeepSeek-V4.1-Flash-1214" if name == OPEN_CHAT_EDITIONS[slug]
             else "mistralai/NemoChonk-Nano-95B-A7B-Preview", providers=[host])
        for name in (OPEN_CHAT_EDITIONS[slug], base_id, base_id + "-thinking", base_id + "-other")
    ]

    def detail(url, **kwargs):
        row = next(row for row in rows if url == intake.OU + "/" + row["id"])
        price = dict(known=True, input_per_mtok=0.15, output_per_mtok=0.60, cache_read_per_mtok=0.03)
        own = dict(host, pricing=price, supports_streaming=True, supports_tools=host_tools)
        return dict(row, providers=[own, dict(name="other", supports_tools=True)])

    monkeypatch.setenv("OPENUNCENSORED_API_KEY", "fixture")
    monkeypatch.setattr(intake, "fetch_json", detail)
    monkeypatch.setattr(_open_edition, "inventory", lambda *_: rows)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: True)
    monkeypatch.setattr(_open_edition, "_stream", lambda *_: True)
    path = tmp_path / "openuncensored.json"
    for cycle in range(2):
        adapter = _open_edition.OpenEditionCatalog(slug, "Sample", 1000000, None, path)
        if cycle:
            monkeypatch.setattr(adapter, "_probe_model", lambda *_: pytest.fail("re-probed a healthy model"))
        adapter.write_provider_manifest(adapter.fetch())
        published = {r["id"]: r for r in json.loads(path.read_text())["models"]}
        for row in rows:
            model = published[slug + "/" + row["id"]]
            assert model["routable"] is True
            eligible = host_tools is True and row["id"] in (base_id, base_id + "-thinking")
            assert model["supported_parameters"] == (["max_tokens", "tools", "tool_choice"] if eligible else ["max_tokens"])
    # Losing the host declaration withdraws tools, not the healthy text route.
    host_tools = False
    adapter.write_provider_manifest(adapter.fetch())
    for model in json.loads(path.read_text())["models"]:
        assert model["routable"] is True
        assert model["supported_parameters"] == ["max_tokens"]


def test_openuncensored_only_qualifies_own_host(tmp_path, monkeypatch):
    from scripts.pricing.providers._open_edition import OpenEditionCatalog

    slug, native = "openuncensored", "new-edition"
    adapter = OpenEditionCatalog(slug, "Sample", 4096, 2048, tmp_path / "fixture.json")
    options = adapter._canary_options(native)
    assert options["extra_body"] == {"routing": {"only": [slug], "allow_fallbacks": False}}
    headers = {"x-ou-provider": slug, "x-ou-model": native, "x-ou-attempts": "1"}
    payload = {"choices": [{"finish_reason": "stop"}]}
    check = options["receipt_check"]
    assert check(httpx.Response(200, headers=headers), payload)
    assert not check(httpx.Response(200, headers=headers), dict(payload, ou={"usage_estimated": True}))
    usage = dict(prompt_tokens=6, completion_tokens=2, total_tokens=8)
    row = dict(model=native, choices=[dict(delta={"content": "PONG"}, finish_reason="stop")], usage=usage)

    def post(url, **kw):
        assert kw["json"]["model"] == native and kw["json"]["routing"] == options["extra_body"]["routing"]
        return httpx.Response(200, headers=headers, text="data: " + json.dumps(row) + "\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(httpx, "post", post)
    assert adapter.spec.stream_check(adapter.spec.base_url, "fixture", native, 32)
    headers["x-ou-provider"] = "venice"
    assert not check(httpx.Response(200, headers=headers), payload)
    assert not adapter.spec.stream_check(adapter.spec.base_url, "fixture", native, 32)
    assert provider_model_operator_held(slug, slug + "/venice--new-edition", native)


@pytest.mark.parametrize("region", ["EEA", "United Kingdom", "United States"])
def test_refresh_drops_rehosted_and_new_partner_models_before_any_probe(tmp_path, monkeypatch, region):
    from scripts.pricing.providers import _direct_openai, _open_edition

    slug = "heabsy"
    launch = OPEN_CHAT_EDITIONS[slug]
    rows = [dict(id=mid, owned_by=slug, context_length=8192) for mid in (launch, "new-id", "gemini-4-argon")]
    monkeypatch.setattr(_open_edition, "inventory", lambda *_: rows)
    monkeypatch.setenv("HEABSY_API_KEY", "fixture")
    checked = []
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: checked.append(kw["model"]) or True)
    stream_ok = True
    monkeypatch.setattr(_open_edition, "_stream", lambda *_: stream_ok)
    adapter = _open_edition.OpenEditionCatalog(slug, "Qwen", 8192, None, tmp_path / "fixture.json")
    price_row = HEABSY[HEABSY.index('<tr><td>'):HEABSY.index('</table>')]
    partner = price_row.replace("Heabsy · EEA", "partner-hosted")
    def page(_):
        return HEABSY.replace(price_row, price_row.replace("new-id", launch) + current +
                              partner.replace("new-id", "gemini-4-argon"))

    direct = price_row.replace("Heabsy · EEA", f"Heabsy · {region}")
    current = direct
    monkeypatch.setattr(intake, "fetch_html", page)
    first = adapter.fetch()
    assert sorted(checked) == sorted([launch, "new-id"])
    assert "heabsy/gemini-4-argon" not in first.prices
    adapter.write_provider_manifest(first)
    checked.clear()
    current = partner
    second = adapter.fetch()
    assert checked == []
    assert set(second.prices) == {"heabsy/" + launch}
    adapter.write_provider_manifest(second)
    saved = json.loads(adapter.manifest_path.read_text())["models"]
    assert {r["upstream_id"] for r in saved if r.get("routable", True)} == {launch}
    current = direct
    stream_ok = False
    adapter.write_provider_manifest(adapter.fetch())
    assert checked == ["new-id"]
    saved = json.loads(adapter.manifest_path.read_text())["models"]
    assert {r["upstream_id"] for r in saved if r.get("routable", True)} == {launch}
    checked.clear()
    stream_ok = True
    adapter.write_provider_manifest(adapter.fetch())
    assert checked == ["new-id"]
    saved = json.loads(adapter.manifest_path.read_text())["models"]
    assert {r["upstream_id"] for r in saved if r.get("routable", True)} == {launch, "new-id"}


@pytest.mark.parametrize("host", ["Heabsy · partner-hosted", "partner-hosted · EEA", "Heabsy · Unknown"])
def test_unreviewed_heabsy_host_is_not_direct(host):
    html = HEABSY.replace("Heabsy · EEA", host)
    assert intake._heabsy_table(html)["new-id"].hold == "third-party"


def test_refuseless_promotion_uses_active_price_but_not_partner_only_offers():
    pricing = dict(input_per_m=0.3, cached_input_per_m=0.1, output_per_m=1.2)
    row = dict(id="new", owned_by="refuseless", abliterated=True,
               pricing=dict(pricing, currency="USD", discounted=True, regular=dict(pricing, input_per_m=2)))
    assert next(intake._refuseless([row])).rates == intake.Rates(300000, 100000, 1200000)
    row["abliterated"] = False
    assert next(intake._refuseless([row])).hold == "third-party"
