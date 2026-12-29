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
    ("three-missing", None),
    ("four-missing", "4 known models are not in the account catalog: cloudflare/a, cloudflare/b, "),
    ("four-off-sale", None),
    ("empty", "1 known models are not in the account catalog: cloudflare/clef$"),
    ("price", "the two account queries disagree on @cf/cloudflare/clef$"),
    ("only-in-one", "the two account queries disagree on @cf/cloudflare/clef-omni$"),
    ("private", "the two account queries disagree on a private model$"),
    ("missing-and-price", "the two account queries disagree on @cf/cloudflare/clef$"),
    ("other-case-task", "the two account queries disagree on @cf/cloudflare/clef-omni$"),
    ("extra", "unexpected rows after short page"),
    ("extra-scoped", "unexpected rows after short page"),
    ("count", "invalid short account page"),
    ("duplicate", "invalid short account page"),
])
def test_cloudflare_short_account_pages_require_independent_agreement(monkeypatch, tmp_path, case, error):
    manifest = tmp_path / "cloudflare.json"
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    missing = {"three-missing": "abc", "four-missing": "abcd", "four-off-sale": "abcd", "missing-and-price": "a"}.get(case, "")
    manifest.write_text(json.dumps({"models": [
        {"id": "cloudflare/" + name, "upstream_id": "@cf/cloudflare/" + name, "input_token_price_per_m": 240_000,
         "output_token_price_per_m": 0, "routable": not (case == "four-off-sale" and name in missing)}
        for name in ("clef", *missing)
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
        if not scoped:
            rows.append({"id": "two", "name": "@cf/embedding", "task": {"name": "Embeddings"}})
        if case == "duplicate":
            rows.append(rows[0])
        if number == 2 and case != ("extra-scoped" if scoped else "extra"):
            rows = []
        response = _short_page(rows, number)
        if case == "count":
            body = response.json()
            body["result_info"]["count"] += 1
            return httpx.Response(200, json=body)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        url = "https://example.test/search?per_page=100"
        if error is None:
            catalog = cf._account_catalog(client, url)
            assert len(catalog["result"]) == 2
            assert list(catalog["kept"]) == ["cloudflare/" + name for name in missing if case == "three-missing"]
        else:
            with pytest.raises(ValueError, match="^cloudflare: " + error):
                cf._account_catalog(client, url)


SCOUT = "@cf/meta/llama-4-scout-17b-16e-instruct"  # Ours is meta-llama/…


@pytest.fixture
def account(monkeypatch, tmp_path):
    """Workers AI's account list, as a dict of native names and prices, and one refresh of it."""
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "1")
    manifest = tmp_path / "cloudflare.json"
    manifest.write_text(json.dumps({"provider": cf.SLUG, "models": []}))
    monkeypatch.setattr(cf, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(cf, "_clairic_canary", lambda *_: True)
    monkeypatch.setattr(cf, "_clef_canary", lambda *_: True)
    sold = {"@cf/cloudflare/clef": 0.24, "@cf/cloudflare/clef-2": 0.24, "@cf/cloudflare/clef-omni": 0.15, SCOUT: 0.27}

    def listed(name, price):
        row = {**_row("any", price), "id": name, "name": name}
        if "/clef" not in name:
            row["properties"]["price"].append({"unit": "per M output tokens", "price": 0.85, "currency": "USD"})
        return row

    def handle(req):
        number = int(req.url.params.get("page", "1"))
        return _short_page([listed(*model) for model in sold.items()] if number == 1 else [], number)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(handle), headers=kwargs["headers"]))

    def refresh():
        result = cf.fetch()
        cf.write_provider_manifest(result)
        rows = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
        return rows, result.price_holds

    rows, holds = refresh()
    assert not holds and [row["upstream_id"] for row in rows.values() if row["routable"] is True] == [
        *sold, "moonshotai/kimi-k3"]
    return sold, refresh, manifest


def test_a_missing_cloudflare_model_keeps_its_row_and_the_others_still_refresh(account):
    # From 2026-12-29 01:02Z on the account list no longer matched the
    # committed rows, and every Workers AI price stayed as it was.
    sold, refresh, manifest = account
    before = json.loads(manifest.read_text())["models"]
    del sold["@cf/cloudflare/clef-2"]
    sold["@cf/cloudflare/clef"] = 0.3
    for _ in range(3):
        rows, holds = refresh()
        assert rows["cloudflare/clef"]["input_token_price_per_m"] == 300_000
        assert rows["cloudflare/clef-2"] == next(row for row in before if row["id"] == "cloudflare/clef-2")
        assert holds == {
            "cloudflare/clef-2": "kept cloudflare/clef-2 on sale: it is missing from Cloudflare's account list"}

    # The route probes found that Cloudflare no longer serves it.
    held = json.loads(manifest.read_text())
    for row in held["models"]:
        if row["id"] == "cloudflare/clef-2":
            row.update(routable=False, routable_reason="provider-route-unserved")
    manifest.write_text(json.dumps(held))
    for _ in range(2):
        rows, holds = refresh()
        assert not holds and rows["cloudflare/clef-2"]["routable"] is False
    assert rows["cloudflare/clef"]["routable"] is True


@pytest.mark.parametrize("on_sale", [True, False], ids=["on-sale", "off-sale"])
@pytest.mark.parametrize("respelled", [SCOUT.replace("meta", "Meta"), SCOUT.replace("meta", "meta-llama")])
def test_a_cloudflare_model_under_another_spelling_waits_for_a_person(account, respelled, on_sale):
    sold, refresh, manifest = account
    committed = json.loads(manifest.read_text())
    scout = next(row for row in committed["models"] if row["upstream_id"] == SCOUT)
    if not on_sale:
        scout.update(routable=False, routable_reason="delisted-upstream", missing_since="2026-12-01T00:00:00Z")
    manifest.write_text(json.dumps(committed))
    del sold[SCOUT]
    sold[respelled] = 0.01
    for _ in range(3):
        rows, holds = refresh()
        assert list(holds) == [scout["id"]] and holds[scout["id"]].endswith("spells its name another way")
        assert rows[scout["id"]] == scout
        assert len(rows) == len(committed["models"])


def test_a_model_private_to_the_cloudflare_account_is_not_listed(account):
    sold, refresh, _manifest = account
    sold["someone@example.test/preview"] = 1_001
    rows, holds = refresh()
    assert not holds and not [model_id for model_id in rows if "someone" in model_id]
