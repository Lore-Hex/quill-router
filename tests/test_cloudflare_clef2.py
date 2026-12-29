import json

import httpx
import pytest

from scripts.pricing.manifest import keep_routes_until_repeated_failure
from scripts.pricing.providers import cloudflare_workers_ai as cf
from tests.pinned_manifests import serve_manifest_rows
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
from trusted_router.model_kinds import model_kind
from trusted_router.provider_contracts import provider_model_available_from_gateway_region


@pytest.mark.parametrize("change", ["healthy", "identity", "output", "no-usage", "unpriced", "unfunded"])
@pytest.mark.parametrize("name,rate", [("clef-2", 0.24), ("clef", 0.24), ("clef-omni", 0.15)])
def test_clef_refresh_and_route_contract(monkeypatch, tmp_path, change, name, rate):
    mid = "cloudflare/" + name
    upstream = "@cf/" + mid
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "0" if change == "unfunded" else "1")
    monkeypatch.setattr(cf, "MANIFEST_PATH", tmp_path / "cloudflare.json")
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    calls = []

    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"result": [{
                "name": upstream, "task": {"name": "Text Generation"},
                "properties": {"context_window": "65536", "price": [] if change == "unpriced" else
                               [{"unit": "per M input tokens", "price": rate, "currency": "USD"}]},
            }]})
        calls.append(req)
        assert req.url.path.endswith("/ai/run/" + upstream) and req.headers["cf-aig-skip-cache"] == "true"
        assert req.headers["cf-aig-collect-log"] == req.headers["cf-aig-collect-log-payload"] == "false"
        assert json.loads(req.content)["model"] == name
        return httpx.Response(200, json={"success": True, "result": {
            "model": "other" if change == "identity" else name,
            "usage": {} if change == "no-usage" else {"input_tokens": 146, "output_tokens": int(change == "output")},
            "answers": {"on": {"type": "noul", "noul": 0.99}},
        }})

    client = httpx.Client
    monkeypatch.setattr(cf.httpx, "Client", lambda **kw: client(**{**kw, "transport": httpx.MockTransport(handle)}))
    price = cf.fetch()
    cf.write_provider_manifest(price)
    row = next(r for r in json.loads(cf.MANIFEST_PATH.read_text())["models"] if r["id"] == mid)
    assert len(calls) == (0 if change == "unfunded" else 1)
    assert row["routable"] is (change == "healthy")
    if change != "healthy":
        return
    assert row["input_token_price_per_m"] == int(rate * 1_000_000) and row["output_token_price_per_m"] == 0
    serve_manifest_rows(monkeypatch, tmp_path, cf.SLUG, [row])
    model = MODELS[mid]
    assert model.input_modalities == ("text",) and model.output_modalities == ("decision",)
    assert model.supports_decide and not model.supports_chat
    assert model_kind(model) == "decision"
    eps = [e for e in MODEL_ENDPOINTS.values() if e.model_id == mid]
    assert [(e.id, e.upstream_id) for e in eps] == [(mid+"@cloudflare-workers-ai/prepaid", upstream)]
    assert eps[0].completion_price_microdollars_per_million_tokens == 0
    assert not provider_model_available_from_gateway_region(cf.SLUG, mid, "eu-west-1")


def _row(name, price=0.24):
    return {
        "id": "id-" + name, "name": "@cf/cloudflare/" + name, "task": {"name": "Text Generation"},
        "properties": {"context_window": "65536",
                       "price": [{"unit": "per M input tokens", "price": price, "currency": "USD"}]},
    }


def _short_page(rows, number=1):
    return httpx.Response(200, json={
        "result": rows, "success": True,
        "result_info": {"total_count": 346, "per_page": 100, "page": number, "count": len(rows)},
    })


DISAGREE = "the two account queries disagree: "
OTHER = "the account list has another name or kind for a model: @cf/cloudflare/a .1 in all.$"


@pytest.mark.parametrize(("case", "error"), [
    ("healthy", None),
    ("three-missing", None),
    ("order", None),
    ("four-missing", "too many models are missing from the account list: @cf/cloudflare/a, @cf/cloudflare/b, "),
    ("empty", "too many models|the two account"),
    ("price", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("price-and-missing", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("true-price", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("id", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("two-prices", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("two-prices-order", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("context", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("task", DISAGREE + "@cf/cloudflare/clef .1 in all.$"),
    ("only-in-one", DISAGREE + "none of ours .1 in all.$"),
    ("respelled", OTHER),
    ("publisher", OTHER.replace("cloudflare/a", "meta/a")),
    ("other-kind", OTHER),
    ("respelled-delisted", OTHER),
    ("extra", "unexpected rows after short page"),
    ("extra-scoped", "unexpected rows after short page"),
    ("count", "invalid short account page"),
    ("duplicate", "invalid short account page"),
    ("no-name", "invalid short account page"),
    ("next", "invalid short account page"),
    ("next-scoped", "invalid short account page"),
    ("cursor", "invalid short account page"),
    ("partial", "invalid short account page"),
])
def test_cloudflare_short_account_pages_require_independent_agreement(monkeypatch, tmp_path, case, error):
    manifest = tmp_path / "cloudflare.json"
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    missing = {"healthy": "", "three-missing": "abc", "four-missing": "abcd", "price": "", "only-in-one": ""}.get(case, "a")
    manifest.write_text(json.dumps({"models": [
        *({"id": "cloudflare/" + name, "upstream_id": "@cf/cloudflare/" + name} for name in ("clef", *missing)),
        # One that left long ago is not missing.
        {"id": "cloudflare/old", "upstream_id": "@cf/cloudflare/old", "routable": False, "routable_reason": "delisted-upstream"},
    ]}))
    if case == "publisher":
        manifest.write_text(manifest.read_text().replace("@cf/cloudflare/a", "@cf/meta/a"))
    if case == "respelled-delisted":
        manifest.write_text(manifest.read_text().replace("cloudflare/a", "cloudflare/b").replace("cloudflare/old", "cloudflare/a"))

    def handle(req):
        scoped = req.url.params.get("task") == "Text Generation"
        number = int(req.url.params.get("page", "1"))
        rows = [] if case == "empty" else [_row("clef", 0.15 if case.startswith("price") and scoped else 0.24)]
        if case == "true-price":
            rows = [_row("clef", True if scoped else 1)]
        if case == "id" and scoped:
            rows[0]["id"] = "another"
        if case in ("two-prices", "two-prices-order", "order"):
            stated = [{"property_id": name, "value": value} for name, value in rows[0]["properties"].items()]
            if case == "two-prices-order" or case == "two-prices" and not scoped:
                stated.insert(0, {"property_id": "price", "value": []})
            if case != "two-prices" and scoped:
                stated.reverse()
            rows[0]["properties"] = stated
        if case == "context" and scoped:
            rows[0]["context_window"] = 65536
        if case == "task" and scoped:
            rows[0]["task"] = {"name": "Embeddings"}
        if case == "only-in-one" and scoped:
            rows.append({**_row("x"), "name": "@cf/acme/secret-launch"})
        if case.startswith("respelled"):
            rows.append(_row("A"))
        if case == "publisher":
            rows.append({**_row("a"), "name": "@cf/meta-llama/a"})
        if case == "other-kind" and not scoped:
            rows.append({**_row("a"), "task": None if number == 2 else {"name": "Embeddings"}})
        if not scoped:
            rows.append({"id": "two", "name": "@cf/embedding", "task": {"name": "Embeddings"}})
            rows.append({**_row("clef-2"), "task": {"name": "text generation"}})
        if case == "no-name":
            rows.append({**_row("x"), "name": scoped or 1})
        if case == "duplicate":
            rows.append(rows[0])
        if number == 2 and case != ("extra-scoped" if scoped else "extra"):
            rows = []
        response = _short_page(rows, number)
        if number == 2 and case == ("next-scoped" if scoped else "next"):
            response.headers["Link"] = '<https://example.test/search?page=3>; Rel=Next, <https://example.test/search?page=3>; Rel=Last'
        if case == "partial":
            response.status_code = 206
        if case == "cursor":
            return httpx.Response(200, json={**response.json(), "next_cursor": "two"})
        if case == "count":
            body = response.json()
            body["result_info"]["count"] += 1
            return httpx.Response(200, json=body)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        url = "https://example.test/search?per_page=100"
        if error is None:
            catalog, gone = cf._account_catalog(client, url)
            # Only what both queries state.
            assert [row["name"] for row in catalog["result"]] == ["@cf/cloudflare/clef"]
            assert gone == {"cloudflare/" + name: "@cf/cloudflare/" + name for name in missing}
        else:
            with pytest.raises(ValueError, match="^cloudflare: (" + error + ")") as raised:
                cf._account_catalog(client, url)
            assert "secret" not in str(raised.value)


SCOUT = "@cf/meta/llama-4-scout-17b-16e-instruct"  # Ours is meta-llama/…
GRANITE = "@cf/ibm-granite/granite-4.0-h-micro"  # Its price comes from the public table.


@pytest.mark.parametrize("gone", [
    ("@cf/cloudflare/clef-2",), ("@cf/cloudflare/clairic-flash",), (SCOUT,), (GRANITE,),
    # Half of the listed models: that is not the API quoting odd prices.
    ("@cf/cloudflare/clef-2", SCOUT, GRANITE),
])
def test_a_missing_cloudflare_model_leaves_sale_only_when_it_stops_answering(monkeypatch, tmp_path, gone):
    # From 2026-12-29 01:02Z on the account list no longer matched the
    # committed rows, and every Workers AI price stayed as it was.
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "1")
    manifest = tmp_path / "cloudflare.json"
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    refusing, tested = set(), []

    def answers(name, right_test):
        assert right_test, name
        tested.append(name)
        return name not in refusing

    monkeypatch.setattr(cf, "_clef_canary", lambda _client, _url, name: answers("@cf/" + name, name in cf.CLEF_MODELS))
    monkeypatch.setattr(cf, "_clairic_canary", lambda _client, _url, name: answers("@cf/" + name, "clairic" in name))
    monkeypatch.setattr(cf, "probe_openai_chat", lambda **kw: answers(kw["model"], (
        "@cf/cloudflare/" not in kw["model"] and kw["require_usage"] and kw["require_message"]
        and kw["require_model_match"] is kw["require_visible_content"] is (kw["model"] == GRANITE))))
    monkeypatch.setattr(cf, "fetch_html", lambda _url: "")
    monkeypatch.setattr(cf, "_table_chat_prices", lambda _html: {GRANITE: cf.ModelPrice(270_000, 850_000)})
    listed = {"@cf/cloudflare/clef": 0.24, "@cf/cloudflare/clef-2": 0.24, "@cf/cloudflare/clef-omni": 0.15,
              "@cf/cloudflare/clairic-flash": 0.1, SCOUT: 0.27, GRANITE: 0.27}

    def handle(req):
        rows = []
        for name, price in listed.items():
            rows.append({**_row("any", price), "id": name, "name": name})
            if name in (SCOUT, GRANITE):
                rows[-1]["properties"]["price"].append({"unit": "per M output tokens", "price": 0.85, "currency": "USD"})
        number = int(req.url.params.get("page", "1"))
        return _short_page(rows if number == 1 else [], number)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(handle), headers=kwargs["headers"]))

    def refresh():
        """One refresh of this provider: its rows by native name, and its held prices."""
        before = json.loads(manifest.read_text())["models"]
        tested.clear()
        cf.UPSTREAM_ID_MAP.clear()  # Every refresh is a new process.
        result = cf.fetch()
        cf.write_provider_manifest(result)
        written = json.loads(manifest.read_text())
        keep_routes_until_repeated_failure(before, written["models"])
        manifest.write_text(json.dumps(written))
        return {row["upstream_id"]: row for row in written["models"]}, list(result.price_holds.values())

    manifest.write_text(json.dumps({"provider": cf.SLUG, "models": []}))
    rows, holds = refresh()
    assert not holds and all(rows[name]["routable"] is True for name in listed)
    committed = {name: rows[name] for name in gone}

    for name in gone:
        del listed[name]
    listed["@cf/cloudflare/clef"] = 0.3
    for _ in range(3):
        rows, holds = refresh()
        assert rows["@cf/cloudflare/clef"]["input_token_price_per_m"] == 300_000
        assert sorted(holds) == sorted(
            f"kept the price of {row['id']}: Cloudflare's account list no longer has this model"
            for row in committed.values())
        for name, row in committed.items():
            assert rows[name] == row and tested.count(name) == 1
            assert cf.UPSTREAM_ID_MAP[row["id"]] == name

    def states():
        return {(rows[name]["routable"], rows[name].get("routable_reason"), rows[name].get("canary_failures")) for name in gone}

    refusing.update(gone)
    for failures in (1, 2):
        rows, _ = refresh()
        assert states() == {(True, None, failures)}
    rows, _ = refresh()
    assert {state[:2] for state in states()} == {(False, "provider-canary-failed")}
    for _ in range(2):
        rows, holds = refresh()
    assert not holds and {state[:2] for state in states()} == {(False, "delisted-upstream")}
    assert all(rows[name]["routable"] is True for name in listed)
