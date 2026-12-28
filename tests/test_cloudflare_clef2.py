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


@pytest.mark.parametrize("case", ["healthy", "missing", "price", "extra", "count", "duplicate"])
def test_cloudflare_short_account_pages_require_independent_agreement(monkeypatch, tmp_path, case):
    manifest = tmp_path / "cloudflare.json"
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    known = "clef-omni" if case == "missing" else "clef"
    manifest.write_text(json.dumps({"models": [
        {"id": "cloudflare/" + known, "upstream_id": "@cf/cloudflare/" + known},
    ]}))

    def handle(req):
        scoped = req.url.params.get("task") == "Text Generation"
        number = int(req.url.params.get("page", "1"))
        price = 0.15 if case == "price" and scoped else 0.24
        rows = [{
            "id": "one", "name": "@cf/cloudflare/clef", "task": {"name": "Text Generation"},
            "properties": {"price": [{"unit": "per M input tokens", "price": price, "currency": "USD"}]},
        }]
        if not scoped:
            rows.append({"id": "two", "name": "@cf/embedding", "task": {"name": "Embeddings"}})
        if case == "duplicate":
            rows.append(rows[0])
        if number == 2 and case != "extra":
            rows = []
        info = {"total_count": 346, "per_page": 100, "page": number, "count": len(rows)}
        if case == "count":
            info["count"] += 1
        return httpx.Response(200, json={"result": rows, "success": True, "result_info": info})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        url = "https://example.test/search?per_page=100"
        if case == "healthy":
            assert len(cf._account_catalog(client, url)["result"]) == 2
        else:
            with pytest.raises(ValueError, match="cloudflare:"):
                cf._account_catalog(client, url)
