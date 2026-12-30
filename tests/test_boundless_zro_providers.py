from __future__ import annotations

import copy
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from scripts.pricing.providers import boundless, zro
from tests.provider_holds import row_taken_down_by_refresh
from trusted_router import refreshed_data
from trusted_router.pricing_approvals import approved_dated_price_transition
from trusted_router.provider_manifest_policy import (
    ZRO_ABYSS_1_PRICE_ENDS_AT,
    provider_manifest_row_pricing_deadlines,
)


def boundless_product(native="mimo-v2.6-pro"):
    return {"@type": "Product", "sku": native, "name": native,
            "additionalProperty": [{"name": "serving", "value": True},
                                   {"name": "supports", "value": "text, reasoning, tool-use, image input"}],
            "offers": [{"priceSpecification": {"unitText": unit, "priceCurrency": "USD", "price": price}}
                       for unit, price in [("per 1M input tokens", 0.435),
                                           ("per 1M output tokens", 0.87),
                                           ("per 1M cached input tokens", 0.0036)]]}


def boundless_html(*products):
    return '<script type="application/ld+json">' + json.dumps({
        "@type": "ItemList", "itemListElement": [{"item": p} for p in products or [boundless_product()]],
    }) + '</script><span>Rounded display: Input $0.44 Cached $0.00</span>'


def boundless_catalog(native="mimo-v2.6-pro"):
    return {"data": [{"id": native, "context_length": 1048576, "pricing": {"input": .435, "output": .87}}]}


def zro_html(native="glm-5.3-flash"):
    return f'''<p>Prices are USD per 1M tokens.</p><table><thead><tr>
    <th>Model</th><th>Context</th><th>Input</th><th>Output</th><th>Cache read</th>
    </tr></thead><tbody><tr><td><a href="/docs/models/{native}">GLM</a><code>{native}</code></td>
    <td>1M</td><td>$0.15</td><td>$0.50</td><td>$0.03</td></tr></tbody></table>'''


def zro_catalog(*ids):
    return {"data": [{"id": native} for native in ids or ["glm-5.3-flash", "zro/glm-5.3-flash"]]}


def test_boundless_exact_jsonld_not_rounded_visible_prices():
    prices, rows = boundless.discover(boundless_catalog(), boundless_html())
    price = prices["xiaomi/mimo-v2.6-pro"]
    assert (price.prompt_micro_per_m, price.completion_micro_per_m, price.tiers[0].prompt_cached_micro_per_m) == (435000, 870000, 3600)
    assert rows["xiaomi/mimo-v2.6-pro"]["input_modalities"] == ["text", "image"]
    assert boundless.canonical_model_id("dsv4") == "deepseek/deepseek-v4-flash-0731"
    assert boundless.canonical_model_id("convaiinnovations/laya") is None


@pytest.mark.parametrize("change", ["currency", "negative", "nan", "cache", "units", "missing", "duplicate"])
def test_boundless_invalid_prices_fail_closed(change):
    p = boundless_product()
    if change == "currency":
        p["offers"][0]["priceSpecification"]["priceCurrency"] = "EUR"
    elif change in {"negative", "nan"}:
        p["offers"][0]["priceSpecification"]["price"] = -1 if change == "negative" else "NaN"
    elif change == "cache":
        p["offers"][2]["priceSpecification"]["price"] = 1
    elif change == "units":
        p["offers"][0]["priceSpecification"]["unitText"] = "per token"
    elif change == "missing":
        p["offers"].pop()
    else:
        p["offers"].append(copy.deepcopy(p["offers"][0]))
    with pytest.raises(RuntimeError):
        boundless.discover(boundless_catalog(), boundless_html(p))


def free_alias_card():
    # Shape of Boundless's 2026-11 free-tier alias card: not served, and its
    # offer has no priceSpecification at all.
    return {"@type": "Product", "sku": "minimax-m3-free", "name": "MiniMax M3",
            "additionalProperty": [{"name": "serving", "value": False},
                                   {"name": "supports", "value": "text, reasoning, tool-use"}],
            "offers": [{"@type": "Offer", "priceCurrency": "USD", "price": 0}]}


def test_boundless_unserved_card_without_rate_card_does_not_hold_the_provider():
    # It held every Boundless price from 2026-10-26 until the 14-day manifest
    # deadline (Sentry QUILL-ROUTER-F8).
    catalog = boundless_catalog()
    catalog["data"].append({"id": "minimax-m3-free", "context_length": 1048576})
    prices, rows = boundless.discover(catalog, boundless_html(boundless_product(), free_alias_card()))
    assert set(prices) == {"xiaomi/mimo-v2.6-pro"}
    free = rows[boundless.canonical_model_id("minimax-m3-free")]
    assert (free["routable"], free["routable_reason"]) == (False, "awaiting-price")


def test_boundless_served_card_without_rate_card_still_fails_closed():
    card = free_alias_card()
    card["additionalProperty"][0]["value"] = True
    with pytest.raises(RuntimeError, match="invalid price units or currency"):
        boundless.discover(boundless_catalog(), boundless_html(boundless_product(), card))


def test_boundless_conflicting_api_rate_and_missing_context_fail():
    payload = boundless_catalog()
    payload["data"][0]["pricing"]["input"] = 1
    with pytest.raises(RuntimeError, match="disagree"):
        boundless.discover(payload, boundless_html())
    payload = boundless_catalog()
    payload["data"][0]["context_length"] = True
    with pytest.raises(RuntimeError, match="context"):
        boundless.discover(payload, boundless_html())


BOUNDLESS_2026_11_07 = Path(__file__).parent / "fixtures/pricing/boundless_models_2026-11-07.html"
# Short identifiers Boundless served before its 2026-11 rate cards renamed
# every model to a qualified ID.
BOUNDLESS_LEGACY_IDS = ("dsv4", "qwen3.6", "nemotron3-super", "glm-5.3", "minimax-m3", "minimax-m3-free",
                        "convaiinnovations/laya")


def boundless_live_cards():
    html = BOUNDLESS_2026_11_07.read_text()
    document = json.loads(html.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    return html, [item["item"] for item in document["itemListElement"]]


def boundless_catalog_for(cards, extra_ids=()):
    rows = []
    for card in cards:
        served = {p["name"]: p["value"] for p in card["additionalProperty"]}.get("serving") is True
        spec = {o["priceSpecification"]["unitText"]: o["priceSpecification"]["price"]
                for o in card["offers"] if "priceSpecification" in o}
        if served and spec:
            rows.append({"id": card["sku"], "context_length": 1048576,
                         "pricing": {"input": spec["per 1M input tokens"], "output": spec["per 1M output tokens"]}})
    by_model = {boundless.canonical_model_id(row["id"]): row for row in rows}
    for native in extra_ids:
        twin = by_model.get(boundless.canonical_model_id(native))
        rows.append({**twin, "id": native} if twin else {"id": native, "context_length": 1048576})
    return {"data": rows}


def test_boundless_2026_11_rate_cards_with_legacy_alias_ids_parse():
    # Refresh run 42359425520 (2026-11-07) held Boundless on "duplicate
    # canonical model ID": the API lists a legacy short ID (dsv4) beside the
    # qualified ID the rate card now names (deepseek/deepseek-v4-flash-0731).
    html, cards = boundless_live_cards()
    prices, rows = boundless.discover(boundless_catalog_for(cards, BOUNDLESS_LEGACY_IDS), html)
    assert len(prices) == 24
    assert rows["deepseek/deepseek-v4-flash-0731"]["upstream_id"] == "deepseek/deepseek-v4-flash-0731"
    assert rows["z-ai/glm-5.3"]["upstream_id"] == "z-ai/glm-5.3"
    # Qualified IDs are not author-prefixed twice, and Nemotron uses the
    # repository-wide ID the card names.
    assert "qwen/qwen3.6-35b-a3b" in prices and "qwen/qwen/qwen3.6-35b-a3b" not in rows
    assert "nvidia/nemotron-3-super-120b-a12b" in prices and "nvidia/nemotron-3-super" not in rows
    assert prices["xiaomi/mimo-v2.6-pro"].tiers[0].prompt_cached_micro_per_m == 3600
    free = rows["minimax/minimax-m3-free"]
    assert (free["upstream_id"], free["routable"], free["routable_reason"]) == ("minimax-m3-free", False, "awaiting-price")
    assert "convaiinnovations/laya" not in rows


def test_boundless_cards_match_a_catalog_of_only_legacy_short_ids():
    html, cards = boundless_live_cards()
    payload = boundless_catalog_for([c for c in cards if c["sku"] == "deepseek/deepseek-v4-flash-0731"])
    payload["data"][0]["id"] = "dsv4"
    prices, rows = boundless.discover(payload, html)
    assert set(prices) == {"deepseek/deepseek-v4-flash-0731"}
    assert rows["deepseek/deepseek-v4-flash-0731"]["upstream_id"] == "dsv4"


def test_boundless_two_served_priced_cards_for_one_model_fail_closed():
    html, cards = boundless_live_cards()
    twin = copy.deepcopy(next(c for c in cards if c["sku"] == "z-ai/glm-5.3"))
    twin["sku"] = "glm-5.3"
    with pytest.raises(RuntimeError, match="duplicate canonical model ID among served rate cards"):
        boundless.discover(boundless_catalog_for(cards), boundless_html(*cards, twin))


@pytest.mark.parametrize("ids", [("glm-5.3-legacy", "z-ai/glm-5.3-legacy"), ("dsv4", "deepseek-v4-flash-0731")])
def test_boundless_alias_ids_without_a_card_naming_one_fail_closed(ids):
    # Neither ID is the identifier of a served rate card: no basis to choose.
    html, cards = boundless_live_cards()
    payload = boundless_catalog_for(cards)
    payload["data"] = [row for row in payload["data"] if row["id"] != "deepseek/deepseek-v4-flash-0731"]
    payload["data"] += [{"id": native, "context_length": 1048576} for native in ids]
    with pytest.raises(RuntimeError, match="duplicate canonical model ID"):
        boundless.discover(payload, html)


@pytest.mark.parametrize("previous_upstream,probed", [("mimo-v2.6-pro", True), ("xiaomi/mimo-v2.6-pro", False)])
def test_boundless_changed_upstream_id_is_canaried_again(monkeypatch, tmp_path, previous_upstream, probed):
    # Picking the rate card's identifier over a legacy alias can move an
    # existing route to a new upstream ID; it must pass a fresh canary.
    manifest = tmp_path / "boundless.json"
    manifest.write_text(json.dumps({"provider": "boundless", "models": [{
        "id": "xiaomi/mimo-v2.6-pro", "upstream_id": previous_upstream, "model_type": "chat", "routable": True,
    }]}))
    monkeypatch.setattr(boundless, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(boundless, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(boundless, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("BOUNDLESS_API_KEY", "fake-key")
    monkeypatch.setattr(boundless, "fetch_json", lambda *_a, **_kw: boundless_catalog("xiaomi/mimo-v2.6-pro"))
    monkeypatch.setattr(boundless, "fetch_html", lambda *_a, **_kw: boundless_html(boundless_product("xiaomi/mimo-v2.6-pro")))
    calls = []
    monkeypatch.setattr(boundless, "probe_openai_chat", lambda **kw: calls.append(kw) or False)
    boundless.fetch()
    row = boundless._DISCOVERED_ROWS["xiaomi/mimo-v2.6-pro"]
    assert [call["model"] for call in calls] == (["xiaomi/mimo-v2.6-pro"] if probed else [])
    assert row.get("routable_reason") == ("provider-canary-failed" if probed else None)


def test_zro_aliases_collapse_and_unpriced_private_retired_routes_stay_out():
    payload = zro_catalog("glm-5.3-flash", "zro/glm-5.3-flash", "auto", "zro/auto",
                          "deepseek-v4.1-private", "dolly1-security-private", "deepseek-v4-flash-0731", "future-model")
    prices, rows = zro.discover(payload, zro_html())
    assert set(prices) == {"z-ai/glm-5.3-flash"}
    assert rows["z-ai/glm-5.3-flash"]["upstream_id"] == "glm-5.3-flash"
    assert prices["z-ai/glm-5.3-flash"].tiers[0].prompt_cached_micro_per_m == 30000
    assert rows["deepseek/deepseek-v4-flash-0731"]["routable"] is False
    assert rows["zro/future-model"]["routable_reason"] == "awaiting-price"
    assert len(rows) == 3


def test_zro_context_is_the_paid_size_not_the_free_allowance():
    # 2026-12-21: the page began to give the Free size after the paid one.
    html = zro_html().replace("<td>1M</td>", "<td><span>1M</span> <span>(256K on Free)</span></td>")
    assert "256K on Free" in html
    assert zro.discover(zro_catalog(), html) == zro.discover(zro_catalog(), zro_html())


@pytest.mark.parametrize("listed,expected", [
    (("$0.30", "$1.10", "$0.01"), (900_000, 3_300_000, 30_000)),  # The subscribers' price.
    (("$1.00", "$4.00", "$0.05"), (1_000_000, 4_000_000, 50_000)),  # A later rise.
])
def test_zro_abyss_1_costs_us_the_top_up_price_from_january(monkeypatch, listed, expected):
    html = zro_html("abyss1")
    for old, new in zip(("$0.15", "$0.50", "$0.03"), listed, strict=True):
        html = html.replace(f"<td>{old}</td>", f"<td>{new}</td>")

    def rates(native="abyss1", page=html):
        prices, _rows = zro.discover(zro_catalog(native), page)
        (tier,) = next(iter(prices.values())).tiers
        return tier.prompt_micro_per_m, tier.completion_micro_per_m, tier.prompt_cached_micro_per_m

    monkeypatch.setattr(zro, "_now", lambda: ZRO_ABYSS_1_PRICE_ENDS_AT - timedelta(seconds=1))
    assert rates() == tuple(zro._usd(value) for value in listed)
    monkeypatch.setattr(zro, "_now", lambda: ZRO_ABYSS_1_PRICE_ENDS_AT)
    assert rates() == rates("zro/abyss1") == expected
    assert rates("glm-5.3-flash", zro_html()) == (150_000, 500_000, 30_000)


def test_zro_abyss_1_decides_price_and_end_from_one_reading_of_the_clock(monkeypatch):
    times = iter([ZRO_ABYSS_1_PRICE_ENDS_AT - timedelta(seconds=1), ZRO_ABYSS_1_PRICE_ENDS_AT])
    monkeypatch.setattr(zro, "_now", lambda: next(times))
    prices, rows = zro.discover(zro_catalog("abyss1"), zro_html("abyss1"))
    assert prices["zro/abyss1"].prompt_micro_per_m == 150_000
    assert rows["zro/abyss1"]["pricing_valid_until"] == ZRO_ABYSS_1_PRICE_ENDS_AT.isoformat()


def test_zro_abyss_1_published_below_the_top_up_price_has_an_end():
    # The published file, not the fixture catalog that tests read by default.
    published = Path(__file__).parents[1] / "src/trusted_router/data/provider_models/zro.json"
    raw = json.loads(published.read_text())
    for row in raw["models"]:  # Zro may drop the model one day.
        price = row.get("input_token_price_per_m")
        if row["id"] == "zro/abyss1" and price and price < zro.ABYSS_1_TOP_UP_PRICE.prompt_micro_per_m:
            assert provider_manifest_row_pricing_deadlines("zro", raw) == {"zro/abyss1": ZRO_ABYSS_1_PRICE_ENDS_AT}


def test_zro_abyss_1_rise_is_approved_whole_and_only_from_january():
    route, day = "zro/abyss1 [zro:zro:abyss1]", ZRO_ABYSS_1_PRICE_ENDS_AT.date()
    (ours,) = zro.ABYSS_1_TOP_UP_PRICE.tiers
    before, after = (300_000, 1_100_000), (ours.prompt_micro_per_m, ours.completion_micro_per_m)
    cached = ((10_000, 0), (ours.prompt_cached_micro_per_m, 0))

    def approved(old, new, today: date = day, name=route):
        return approved_dated_price_transition(name, old, new, today=today)

    assert approved(before, after) and approved(*cached, name=route + " cached-input")
    assert not approved(before, after, day - timedelta(days=1))
    assert not approved(*cached, day - timedelta(days=1), route + " cached-input")
    for partial in ((after[0], before[1]), (before[0], after[1]), (after[0], after[1] * 2)):
        assert not approved(before, partial)
    assert not approved(before, after, name=route.replace("abyss1", "ergo"))


@pytest.mark.parametrize("listed", [True, False])
def test_zro_abyss_1_never_sells_at_the_old_price_after_it_ends(monkeypatch, tmp_path, listed):
    """Also when the January refresh does not find the model, which keeps its old row."""
    def table(native):
        return zro_html(native).split("<tbody>")[1].split("</tbody>")[0]

    html = zro_html("abyss1").replace("</tbody>", table("glm-5.3") + "</tbody>")
    catalog = [zro_catalog("abyss1", "glm-5.3")]
    monkeypatch.setattr(zro, "MANIFEST_PATH", tmp_path / "zro.json")
    monkeypatch.setattr(zro, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(zro, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("ZRO_API_KEY", "fake-key")
    monkeypatch.setattr(zro, "fetch_json", lambda *_a, **_kw: catalog[0])
    monkeypatch.setattr(zro, "fetch_html", lambda *_a, **_kw: html)
    monkeypatch.setattr(zro, "probe_openai_chat", lambda **_kw: True)

    def refresh(now):
        monkeypatch.setattr(zro, "_now", lambda: now)
        zro.write_provider_manifest(zro.fetch())
        raw = json.loads(zro.MANIFEST_PATH.read_text())
        (row,) = [row for row in raw["models"] if row["id"] == "zro/abyss1"]
        return row["input_token_price_per_m"], provider_manifest_row_pricing_deadlines("zro", raw)

    end = {"zro/abyss1": ZRO_ABYSS_1_PRICE_ENDS_AT}
    assert refresh(ZRO_ABYSS_1_PRICE_ENDS_AT - timedelta(hours=1)) == (150_000, end)
    if not listed:
        catalog[0] = zro_catalog("glm-5.3")
    assert refresh(ZRO_ABYSS_1_PRICE_ENDS_AT) == ((900_000, {}) if listed else (150_000, end))


@pytest.mark.parametrize("old,new", [("$0.15", "$-1"), ("$0.15", "$NaN"), ("$0.03", "$1"),
                                    ("USD", "EUR"), ("1M tokens", "1K tokens"), ("<td>1M", "<td>0M")])
def test_zro_invalid_units_prices_context_fail(old, new):
    with pytest.raises(RuntimeError):
        zro.discover(zro_catalog(), zro_html().replace(old, new))


@pytest.mark.parametrize("module,catalog,html,expected", [
    (boundless, boundless_catalog, boundless_html, "xiaomi/mimo-v2.6-pro"),
    (zro, zro_catalog, zro_html, "z-ai/glm-5.3-flash"),
])
def test_dynamic_discovery_and_canary_fail_closed(module, catalog, html, expected, monkeypatch, tmp_path):
    monkeypatch.setattr(module, "MANIFEST_PATH", tmp_path / "models.json")
    monkeypatch.setenv(module.SLUG.upper() + "_API_KEY", "fake-key")
    monkeypatch.setattr(module, "fetch_json", lambda *_a, **_kw: catalog())
    monkeypatch.setattr(module, "fetch_html", lambda *_a, **_kw: html())
    calls = []
    monkeypatch.setattr(module, "probe_openai_chat", lambda **kw: calls.append(kw) or False)
    result = module.fetch()
    module.write_provider_manifest(result)
    row = json.loads(module.MANIFEST_PATH.read_text())["models"][0]
    assert row["id"] == expected and row["routable"] is False
    assert calls[0]["require_usage"] and calls[0]["expected_content"] == "PONG"
    monkeypatch.delenv(module.SLUG.upper() + "_API_KEY")
    with pytest.raises(RuntimeError, match="required"):
        module.fetch()
    with pytest.raises(RuntimeError, match="fetch must succeed"):
        module.write_provider_manifest(result)


@pytest.mark.parametrize("healthy", [False, True])
def test_zro_rejected_minimax_requires_fresh_success_to_recover(monkeypatch, tmp_path, healthy):
    model = "minimax/minimax-m3.1-flash"
    native = "minimax-m3.1-flash"
    manifest = tmp_path / "zro.json"
    manifest.write_text(json.dumps({"provider": "zro", "models": [{
        "id": model, "upstream_id": native, "model_type": "chat",
        "routable": False, "routable_reason": "provider-canary-failed",
    }]}))
    monkeypatch.setattr(zro, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(zro, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(zro, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("ZRO_API_KEY", "test-key")
    monkeypatch.setattr(zro, "fetch_json", lambda *_a, **_kw: zro_catalog(native))
    monkeypatch.setattr(zro, "fetch_html", lambda *_a, **_kw: zro_html(native))
    calls = []
    monkeypatch.setattr(zro, "probe_openai_chat", lambda **kw: calls.append(kw) or healthy)
    zro.write_provider_manifest(zro.fetch())
    row = json.loads(manifest.read_text())["models"][0]
    assert calls[0]["model"] == native
    assert calls[0]["require_usage"] is True
    assert row["routable"] is healthy
    assert row.get("routable_reason") == (None if healthy else "provider-canary-failed")


@pytest.mark.parametrize("module,catalog,html", [(boundless, boundless_catalog, boundless_html), (zro, zro_catalog, zro_html)])
def test_empty_duplicate_catalog_and_new_versions(module, catalog, html):
    with pytest.raises(RuntimeError):
        module.discover({"data": []}, html())
    payload = catalog()
    payload["data"].append(copy.deepcopy(payload["data"][0]))
    with pytest.raises(RuntimeError):
        module.discover(payload, html())
    native = "glm-5.4"
    new_html = boundless_html(boundless_product(native)) if module is boundless else zro_html(native)
    assert "z-ai/glm-5.4" in module.discover(catalog(native), new_html)[0]


_MANIFEST_DIR = refreshed_data.PROVIDER_MODELS


def _manifest_rows(slug: str) -> list[dict]:
    rows = json.loads((_MANIFEST_DIR / f"{slug}.json").read_text(encoding="utf-8"))["models"]
    return [row for row in rows if isinstance(row, dict)]


def _published_route_disagreements(module, endpoints, rows, *, settlement_only=False) -> list[str]:
    """The prepaid routes a discovered provider publishes, against its manifest.

    The hourly refresh withholds (canary failure) or delists (two fresh API
    misses, or an explicit retirement) individual routes, so the check follows
    whatever the committed manifest marks routable instead of pinning one
    live model: every published route is a routable manifest row, served by
    that row's upstream ID, billed in Credits with a cached-input rate, and
    no withheld or retired row is ever published. At least one route must be
    published, so the check cannot pass vacuously.

    `settlement_only` endpoints are a provider-held provider's retained
    tariffs, never routed. They are built from the snapshot the refresh wrote
    before its unserved-route step ran, so a row that step has just held still
    has its tariff there; a row unroutable for any other reason must not."""
    slug = module.SLUG
    by_id = {row["id"]: row for row in rows if isinstance(row.get("id"), str)}
    published = [e for e in endpoints if e.provider == slug]
    problems: list[str] = []
    if not published:
        problems.append(f"{slug}: no published prepaid routes")
    for e in published:
        row = by_id.get(e.model_id)
        if row is None:
            problems.append(f"{slug}: {e.model_id} published without a manifest row")
            continue
        if row.get("routable") is False and not (settlement_only and row_taken_down_by_refresh(row)):
            problems.append(f"{slug}: {e.model_id} published while {row.get('routable_reason')}")
        if e.upstream_id != row.get("upstream_id"):
            problems.append(f"{slug}: {e.model_id} upstream {e.upstream_id} != manifest {row.get('upstream_id')}")
        if module.canonical_model_id(e.upstream_id) != e.model_id:
            problems.append(f"{slug}: {e.upstream_id} does not canonicalize to {e.model_id}")
        if slug == "zro" and e.upstream_id.startswith("zro/"):
            problems.append(f"zro: {e.model_id} must use the bare upstream ID")
        if e.usage_type != "Credits":
            problems.append(f"{slug}: {e.model_id} usage {e.usage_type}")
        if not e.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens > 0:
            problems.append(f"{slug}: {e.model_id} has no cached-input rate")
    return problems


def test_published_route_check_follows_the_manifest():
    """A delisted or retired route drops out and the check still holds; it
    still fails on a real mismatch."""
    from types import SimpleNamespace

    tier = SimpleNamespace(prompt_cached_price_microdollars_per_million_tokens=40000)

    def endpoint(model_id, upstream_id, usage_type="Credits", cached_tier=tier):
        return SimpleNamespace(provider="zro", model_id=model_id, upstream_id=upstream_id,
                               usage_type=usage_type, price_tiers=[cached_tier])

    rows = [{"id": "z-ai/glm-5.3", "upstream_id": "glm-5.3"},
            {"id": "z-ai/glm-5.3-flash", "upstream_id": "glm-5.3-flash"}]
    both = [endpoint("z-ai/glm-5.3", "glm-5.3"), endpoint("z-ai/glm-5.3-flash", "glm-5.3-flash")]
    assert not _published_route_disagreements(zro, both, rows)
    retired = [rows[0], dict(rows[1], routable=False, routable_reason="provider-retired")]
    assert not _published_route_disagreements(zro, both[:1], retired)
    # A retired route that is still published, as a route or a retained tariff.
    assert _published_route_disagreements(zro, both, retired)
    assert _published_route_disagreements(zro, both, retired, settlement_only=True)
    # A route the refresh has just held as unserved: never published as a
    # route; its retained settlement tariff is still in that refresh's snapshot.
    held_unserved = [rows[0], dict(
        rows[1], routable=False, routable_reason="provider-route-unserved",
        unserved_held_at="2026-11-26T07:32:00Z",
    )]
    assert _published_route_disagreements(zro, both, held_unserved)
    assert not _published_route_disagreements(zro, both, held_unserved, settlement_only=True)
    # Nothing published at all.
    assert _published_route_disagreements(zro, [], rows)
    # A route with no manifest row, a different upstream, a prefixed upstream,
    # the wrong billing unit, or no cached-input rate.
    assert _published_route_disagreements(zro, [*both, endpoint("z-ai/glm-6", "glm-6")], rows)
    assert _published_route_disagreements(zro, [endpoint("z-ai/glm-5.3", "glm-5.3-flash")], rows)
    assert _published_route_disagreements(
        zro, [endpoint("z-ai/glm-5.3", "zro/glm-5.3")], [dict(rows[0], upstream_id="zro/glm-5.3")])
    assert _published_route_disagreements(zro, [endpoint("z-ai/glm-5.3", "glm-5.3", usage_type="BYOK")], rows)
    no_cache = SimpleNamespace(prompt_cached_price_microdollars_per_million_tokens=0)
    assert _published_route_disagreements(zro, [endpoint("z-ai/glm-5.3", "glm-5.3", cached_tier=no_cache)], rows)


def test_zro_retired_models_stay_unroutable():
    """Zro's retired-models page (2026-11-11) lists GLM-5.3 Flash and Dolly 1
    Security as no longer offered, with no reroute; Dolly 2 Security replaces
    Dolly 1. The manifest keeps their rows, unroutable."""
    rows = {row["id"]: row for row in _manifest_rows("zro")}
    for model_id in ("z-ai/glm-5.3-flash", "zro/dolly1-security"):
        assert rows[model_id]["routable"] is False
        assert rows[model_id]["routable_reason"] == "provider-retired"


def test_registration_and_published_pricing(client):
    from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
    from trusted_router.catalog import MODEL_ENDPOINTS, PROVIDERS
    from trusted_router.catalog_data import GATEWAY_PREPAID_PROVIDER_SLUGS
    from trusted_router.catalog_registry import HELD_PREPAID_SETTLEMENT_ENDPOINTS
    from trusted_router.provider_contracts import PREPAID_PROVIDER_HOLD_REASONS
    from trusted_router.providers import OPENAI_COMPATIBLE_PROVIDERS

    root = Path(__file__).resolve().parents[1]
    for module in (boundless, zro):
        slug = module.SLUG
        assert slug in GATEWAY_PREPAID_PROVIDER_SLUGS
        assert OPENAI_COMPATIBLE_PROVIDERS[slug][1] == module.BASE_URL
        assert any(item[0] == slug for item in _DISCOVERABLE_MANIFEST_PROVIDERS)
        assert f"{slug.upper()}_API_KEY:trustedrouter-{slug}-api-key" in (root / ".github/workflows/refresh-prices.yml").read_text()
        endpoints = [e for key, e in MODEL_ENDPOINTS.items() if key.endswith(f"@{slug}/prepaid")]
        if slug in PREPAID_PROVIDER_HOLD_REASONS:
            # An operator hold keeps every route dark; its retained settlement
            # tariffs must still agree with the manifest.
            assert not endpoints
            held = [e for key, e in HELD_PREPAID_SETTLEMENT_ENDPOINTS.items() if key.endswith(f"@{slug}/prepaid")]
            assert not _published_route_disagreements(
                module, held, _manifest_rows(slug), settlement_only=True,
            )
        else:
            assert not _published_route_disagreements(module, endpoints, _manifest_rows(slug))
        page = client.get(f"/providers/{slug}")
        assert page.status_code == 200
        # The model table (with its "Cached input" column) shows only when the
        # provider serves models; a held provider's page has none to list.
        assert ("Cached" in page.text) == bool(endpoints)
        assert all(e.model_id in page.text for e in endpoints)
        assert not PROVIDERS[slug].provider_e2ee
    assert not PROVIDERS["boundless"].provider_zero_data_retention
    assert PROVIDERS["zro"].provider_zero_data_retention
    assert not PROVIDERS["hyperbolic"].supports_prepaid
    assert client.get("/providers/hyperbolic").status_code == 200
    assert not any(ep.provider == "hyperbolic" for ep in MODEL_ENDPOINTS.values())


def test_zro_duplicate_aliases_do_not_break_hourly_coverage(monkeypatch):
    from scripts import check_price_coverage as coverage

    monkeypatch.setattr(coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS", (
        ("zro", zro.URL, ("ZRO_API_KEY",), zro.canonical_model_id),
    ))
    payload = zro_catalog("glm-5.3-flash", "zro/glm-5.3-flash", "auto", "zro/auto")
    warnings, info = coverage._model_discovery_audit(
        fetch_text=lambda _url: "",
        fetch_json=lambda url, _env: payload if url == zro.URL else {"data": []},
        published_model_ids=set(),
    )
    assert not [warning for warning in warnings if warning.startswith("zro:")]
    assert any(line.startswith("zro:") for line in info)


def test_zro_prefix_only_new_model_still_triggers_coverage(monkeypatch):
    from scripts import check_price_coverage as coverage

    monkeypatch.setattr(coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS", (
        ("zro", zro.URL, ("ZRO_API_KEY",), zro.canonical_model_id),
    ))
    warnings, _ = coverage._model_discovery_audit(
        fetch_text=lambda _url: "",
        fetch_json=lambda url, _env: zro_catalog("zro/glm-5.4") if url == zro.URL else {"data": []},
        published_model_ids=set(),
    )
    assert any("zro:" in warning and "glm-5.4" in warning for warning in warnings)


def test_boundless_legacy_short_ids_do_not_read_as_unpublished_models(monkeypatch, tmp_path):
    # Snapshot CI 42372491661: once the manifest routed z-ai/glm-5.3-flash
    # through its rate-card ID, the API's legacy short ID glm-5.3-flash was
    # reported as an unpublished model. A short ID for a routed model is the
    # alias discovery collapses; a short ID for an unknown model still warns.
    from scripts import check_price_coverage as coverage

    manifest_dir = tmp_path / "provider_models"
    manifest_dir.mkdir()
    (manifest_dir / "boundless.json").write_text(json.dumps({"models": [
        {"id": "z-ai/glm-5.3-flash", "upstream_id": "z-ai/glm-5.3-flash", "routable": True},
    ]}))
    monkeypatch.setattr(coverage, "MANIFEST_DIR", manifest_dir)
    monkeypatch.setattr(coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS", (
        ("boundless", boundless.URL, ("BOUNDLESS_API_KEY",), boundless.canonical_model_id),
    ))

    def audit(*ids):
        return coverage._model_discovery_audit(
            fetch_text=lambda _url: "",
            fetch_json=lambda url, _env: {"data": [{"id": i} for i in ids]} if url == boundless.URL else {"data": []},
            published_model_ids=set(),
        )

    warnings, info = audit("glm-5.3-flash", "z-ai/glm-5.3-flash")
    assert not [w for w in warnings if w.startswith("boundless:")]
    assert any(line.startswith("boundless: model discovery matched catalog") for line in info)
    warnings, _ = audit("glm-5.3-flash", "z-ai/glm-5.3-flash", "glm-9-preview")
    assert any("boundless:" in w and "glm-9-preview" in w for w in warnings)


def test_boundless_gemma_short_alias_collapses_onto_its_card():
    html, cards = boundless_live_cards()
    prices, rows = boundless.discover(boundless_catalog_for(cards, ("gemma4-31b",)), html)
    assert rows["google/gemma-4-31b-it"]["upstream_id"] == "google/gemma-4-31b-it"
    assert "boundless/gemma4-31b" not in rows


@pytest.mark.parametrize("listed_sku", [True, False])
def test_boundless_abliterated_legacy_id_never_becomes_the_inference_target(listed_sku):
    sku = "boundless/deepseek-v4.1-flash-1017-abliterated"
    legacy = "deepseek-v4.1-flash-abliterated"
    cards = [boundless_product(), boundless_product(sku)]
    payload = boundless_catalog_for(cards, (legacy,))
    if not listed_sku:
        payload["data"] = [row for row in payload["data"] if row["id"] != sku]
    prices, rows = boundless.discover(payload, boundless_html(*cards))
    assert boundless.canonical_model_id(legacy) == sku
    assert legacy not in rows
    if listed_sku:
        assert sku in prices
        assert rows[sku]["upstream_id"] == sku
    else:
        assert sku not in prices
        assert rows[sku]["routable"] is False


GPT_OSS_120B = "openai/gpt-oss-120b"
# A healthy Boundless route outside the 2026-11-26 retirement, so it stays served.
BOUNDLESS_CONTROL = "deepseek/deepseek-v4.1-flash-1017"


def test_boundless_gpt_oss_120b_is_held_while_the_provider_rejects_it():
    # Since 2026-11-22 every configured-route probe fails with HTTP 400 code 404
    # (Sentry QUILL-ROUTER-J1) although Boundless's public catalog still lists
    # this exact id as serving. Only this route is held; the others serve.
    from tests import catalog_vehicles

    assert boundless._OPERATOR_HOLD_REASONS == {GPT_OSS_120B: "provider-access-unavailable"}
    rows = {row["id"]: row for row in _manifest_rows("boundless")}
    # The upstream id is the catalog id verbatim: no mapping drift to fix.
    assert rows[GPT_OSS_120B]["upstream_id"] == GPT_OSS_120B
    assert rows[GPT_OSS_120B]["routable"] is False
    assert rows[GPT_OSS_120B]["routable_reason"] == "provider-access-unavailable"
    # The control serves, unless the refresh itself holds it as unserved.
    control_held = row_taken_down_by_refresh(rows[BOUNDLESS_CONTROL])
    assert rows[BOUNDLESS_CONTROL].get("routable") is not False or control_held
    built = catalog_vehicles.registry_endpoints()
    assert f"{GPT_OSS_120B}@boundless/prepaid" not in built
    assert f"{BOUNDLESS_CONTROL}@boundless/prepaid" in built or control_held


def test_boundless_gpt_oss_hold_survives_refresh_canary_and_price_index(monkeypatch, tmp_path):
    # Neither a fresh serving listing with a price nor a passing canary may
    # re-admit the route, and its price stays out of the index: only deleting
    # the hold entry does.
    from scripts.pricing import refresh

    manifest = tmp_path / "boundless.json"
    committed = {row["id"]: row for row in _manifest_rows("boundless")}
    models = [dict(committed[model_id]) for model_id in (GPT_OSS_120B, BOUNDLESS_CONTROL)]
    for row in models:
        row["routable"] = True
        row.pop("routable_reason", None)
    manifest.write_text(json.dumps({"provider": "boundless", "models": models}))
    catalog = {"data": [
        {"id": model_id, "context_length": 131072, "pricing": {"input": .435, "output": .87}}
        for model_id in (GPT_OSS_120B, BOUNDLESS_CONTROL)
    ]}
    monkeypatch.setattr(boundless, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(boundless, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(boundless, "UPSTREAM_ID_MAP", {})
    monkeypatch.setenv("BOUNDLESS_API_KEY", "fake-key")
    monkeypatch.setattr(boundless, "fetch_json", lambda *_a, **_kw: catalog)
    monkeypatch.setattr(boundless, "fetch_html", lambda *_a, **_kw: boundless_html(
        boundless_product(GPT_OSS_120B), boundless_product(BOUNDLESS_CONTROL)))
    monkeypatch.setattr(boundless, "models_requiring_canary",
                        lambda *_a, **_kw: frozenset({GPT_OSS_120B, BOUNDLESS_CONTROL}))
    monkeypatch.setattr(boundless, "probe_openai_chat", lambda **_kw: True)

    result = boundless.fetch()
    assert boundless._DISCOVERED_ROWS[GPT_OSS_120B]["routable"] is True
    assert GPT_OSS_120B in result.prices
    assert result.price_index_model_ids == frozenset({BOUNDLESS_CONTROL})
    boundless.write_provider_manifest(result)

    by_id = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert by_id[GPT_OSS_120B]["routable"] is False
    assert by_id[GPT_OSS_120B]["routable_reason"] == "provider-access-unavailable"
    assert by_id[GPT_OSS_120B]["upstream_id"] == GPT_OSS_120B
    assert "routable_reason" not in by_id[BOUNDLESS_CONTROL]
    # The hourly refresh keeps held rows out of snapshot endpoints (#2777).
    assert GPT_OSS_120B in refresh._manifest_held_routes()["boundless"]


def test_boundless_gpt_oss_120b_is_out_of_the_committed_snapshot():
    snapshot = json.loads((_MANIFEST_DIR.parent / "openrouter_snapshot.json").read_text(encoding="utf-8"))
    model = next(model for model in snapshot["models"] if model["id"] == GPT_OSS_120B)
    providers = {e.get("tr_provider_slug") for e in model["endpoints"]}
    assert "boundless" not in providers
    assert providers  # Other hosts still serve it.
