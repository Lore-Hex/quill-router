import json

import httpx
import pytest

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


@pytest.mark.parametrize(("case", "error"), [
    ("healthy", None),
    ("three-withdrawn", None),
    ("four-withdrawn", "4 known models are not in the account catalog: @cf/cloudflare/a, @cf/cloudflare/b, "),
    ("empty", "1 known models are not in the account catalog: @cf/cloudflare/clef"),
    ("price", "the two account queries disagree on @cf/cloudflare/clef$"),
    ("only-in-one", "the two account queries disagree on @cf/cloudflare/clef-omni$"),
    ("private", "the two account queries disagree on a private model$"),
    ("withdrawn-and-price", "the two account queries disagree on @cf/cloudflare/clef$"),
    ("other-case-task", "the two account queries disagree on @cf/cloudflare/clef-omni$"),
    ("renamed", "the account catalog spells these another way: @cf/cloudflare/clef-omni$"),
    ("partial", "invalid short account page"),
    ("cursor", "invalid short account page"),
    ("extra", "unexpected rows after short page"),
    ("count", "invalid short account page"),
    ("duplicate", "invalid short account page"),
])
def test_cloudflare_short_account_pages_require_independent_agreement(monkeypatch, tmp_path, case, error):
    manifest = tmp_path / "cloudflare.json"
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    known = ["clef", *{"three-withdrawn": "abc", "four-withdrawn": "abcd", "withdrawn-and-price": "a"}.get(case, "")]
    if case == "renamed":
        known.append("clef-omni")
    manifest.write_text(json.dumps({"models": [
        {"id": "cloudflare/" + name, "upstream_id": "@cf/cloudflare/" + name} for name in known
    ]}))

    def handle(req):
        scoped = req.url.params.get("task") == "Text Generation"
        number = int(req.url.params.get("page", "1"))
        rows = [] if case == "empty" else [_row("clef", 0.15 if case.endswith("price") and scoped else 0.24)]
        if case == "only-in-one" and scoped:
            rows.append(_row("clef-omni"))
        if case == "private" and scoped:
            rows.append({**_row("clef-omni"), "name": "someone@example.test/preview"})
        if case == "other-case-task" and not scoped:
            rows.append({**_row("clef-omni"), "task": {"name": "text generation"}})
        if case == "renamed":
            rows.append(_row("Clef-Omni"))
        if not scoped:
            rows.append({"id": "two", "name": "@cf/embedding", "task": {"name": "Embeddings"}})
        if case == "duplicate":
            rows.append(rows[0])
        if number == 2 and case != "extra":
            rows = []
        response = _short_page(rows, number)
        body = response.json()
        if case == "count":
            body["result_info"]["count"] += 1
        if case == "cursor" and number == 1:
            body["next_cursor"] = "more"
        return httpx.Response(206 if case == "partial" and number == 1 else 200, json=body)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        url = "https://example.test/search?per_page=100"
        if error is None:
            assert len(cf._account_catalog(client, url)["result"]) == 2
        else:
            with pytest.raises(ValueError, match="^cloudflare: " + error):
                cf._account_catalog(client, url)


def test_a_withdrawn_cloudflare_model_leaves_sale_and_the_others_still_refresh(monkeypatch, tmp_path):
    # From 2026-12-29 01:02Z on the account catalog no longer matched the
    # committed rows, and every Workers AI price stayed as it was.
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "1")
    manifest = tmp_path / "cloudflare.json"
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(cf, "_clairic_canary", lambda *_: True)
    monkeypatch.setattr(cf, "_clef_canary", lambda *_: True)
    sold = {"clef": 0.24, "clef-2": 0.24, "clef-omni": 0.15}

    def handle(req):
        number = int(req.url.params.get("page", "1"))
        return _short_page([_row(name, price) for name, price in sold.items()] if number == 1 else [], number)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(handle), headers=kwargs["headers"]))

    def refresh():
        cf.write_provider_manifest(cf.fetch())
        return {row["id"]: row for row in json.loads(manifest.read_text())["models"]}

    manifest.write_text(json.dumps({"provider": cf.SLUG, "models": []}))
    assert all(refresh()["cloudflare/" + name]["routable"] is True for name in sold)

    del sold["clef-2"]
    sold["clef"] = 0.3
    rows = refresh()
    assert rows["cloudflare/clef"]["input_token_price_per_m"] == 300_000
    assert rows["cloudflare/clef-2"]["routable"] is True  # Missed once.
    rows = refresh()
    assert (rows["cloudflare/clef-2"]["routable"], rows["cloudflare/clef-2"]["routable_reason"]) == (
        False, "delisted-upstream")
    assert rows["cloudflare/clef"]["routable"] is True
    assert rows["cloudflare/clef-omni"]["routable"] is True
