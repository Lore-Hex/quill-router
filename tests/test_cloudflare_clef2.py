import json

import httpx
import pytest

from scripts.pricing.providers import cloudflare_workers_ai as cf
from tests.pinned_manifests import serve_manifest_rows
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
from trusted_router.provider_contracts import provider_model_available_from_gateway_region


@pytest.mark.parametrize("change", ["healthy", "identity", "output", "no-usage", "unpriced", "unfunded"])
def test_clef2_refresh_and_route_contract(monkeypatch, tmp_path, change):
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
                "name": cf.CLEF2_UPSTREAM, "task": {"name": "Text Generation"},
                "properties": {"context_window": "65536", "price": [] if change == "unpriced" else
                               [{"unit": "per M input tokens", "price": 0.24, "currency": "USD"}]},
            }]})
        calls.append(req)
        assert req.url.path.endswith("/ai/run/@cf/cloudflare/clef-2") and req.headers["cf-aig-skip-cache"] == "true"
        assert req.headers["cf-aig-collect-log"] == req.headers["cf-aig-collect-log-payload"] == "false"
        assert json.loads(req.content)["model"] == "clef-2"
        return httpx.Response(200, json={"success": True, "result": {
            "model": "other" if change == "identity" else "clef-2",
            "usage": {} if change == "no-usage" else {"input_tokens": 146, "output_tokens": int(change == "output")},
            "answers": {"on": {"type": "noul", "noul": 0.99}},
        }})

    client = httpx.Client
    monkeypatch.setattr(cf.httpx, "Client", lambda **kw: client(**{**kw, "transport": httpx.MockTransport(handle)}))
    price = cf.fetch()
    cf.write_provider_manifest(price)
    row = next(r for r in json.loads(cf.MANIFEST_PATH.read_text())["models"] if r["id"] == cf.CLEF2_MODEL)
    assert len(calls) == (0 if change == "unfunded" else 1)
    assert row["routable"] is (change == "healthy")
    if change != "healthy":
        return
    assert row["input_token_price_per_m"] == 240_000 and row["output_token_price_per_m"] == 0
    serve_manifest_rows(monkeypatch, tmp_path, cf.SLUG, [row])
    model = MODELS[cf.CLEF2_MODEL]
    assert model.input_modalities == ("text",) and model.output_modalities == ("decision",)
    eps = [e for e in MODEL_ENDPOINTS.values() if e.model_id == cf.CLEF2_MODEL]
    assert [(e.id, e.upstream_id) for e in eps] == [(cf.CLEF2_MODEL+"@cloudflare-workers-ai/prepaid", cf.CLEF2_UPSTREAM)]
    assert eps[0].completion_price_microdollars_per_million_tokens == 0
    assert not provider_model_available_from_gateway_region(cf.SLUG, cf.CLEF2_MODEL, "eu-west-1")
