import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from scripts.pricing.providers import scaledown_toolcall as tool
from scripts.pricing.refresh import (
    PROVIDER_SLUGS,
    _held_route,
    _index_provider_prices,
    _write_provider_manifests,
)
from tests import provider_holds
from tests.fixture_routes import bypass_catalog_caches
from tests.pinned_manifests import serve_committed_route
from tests.test_authorize_one_clock_reading import _authorize_at
from trusted_router import catalog_ingest as ingest
from trusted_router import catalog_registry
from trusted_router.money import token_cost_microdollars
from trusted_router.provider_contracts import provider_model_available_from_gateway_region
from trusted_router.provider_lifecycle import provider_price_microdollars, provider_pricing_schedule
from trusted_router.routing_candidates import _is_regular_chat_model
from trusted_router.storage import STORE

ROUTE = tool.MODEL + "@scaledown/prepaid"
POLICY = {"only": ["scaledown"], "allow_fallbacks": False, "usage": "credits"}


def reply():
    return {"model": "toolcall", "choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
        "function": {"name": "select_label", "arguments": '{"label":"blue"}'}}]}}],
        "usage": {"prompt_tokens": 128, "completion_tokens": 20, "total_tokens": 148}}


def test_toolcall_accepts_only_the_reviewed_search_header_and_body(monkeypatch):
    body = f"# Toolcall overview\n\n{tool.RATE}\n"
    monkeypatch.setattr(tool, "REVIEWED_OVERVIEW", hashlib.sha256(body.strip().encode()).hexdigest())
    for prefix in ("", tool.SEARCH_HEADER + "\n"):
        assert tool.reviewed_price(prefix + body) == tool.ModelPrice(50_000, 0)
        assert tool.reviewed_price(prefix + body + "\nMinimum request charge applies.") is None
        assert tool.reviewed_price(prefix + body.replace("$0.05", "$0.50")) is None
    altered = tool.SEARCH_HEADER.replace("  method: GET", "  minimum_fee: $1\n  method: GET")
    assert tool.reviewed_price(altered + body) is None
    assert tool.reviewed_price(tool.SEARCH_HEADER * 2 + body) is None


@pytest.mark.parametrize("mutation", ["total", "bool", "tool", "args", "wrong-model", "prose", "empty", "redirect"])
def test_canary_rejects_wrong_results(mutation):
    response = reply()
    message = response["choices"][0]["message"]
    if mutation == "total":
        response["usage"]["total_tokens"] = 100
    elif mutation == "bool":
        response["usage"].update(completion_tokens=False, total_tokens=128)
    elif mutation == "tool":
        message["tool_calls"][0]["function"]["name"] = "other"
    elif mutation == "args":
        message["tool_calls"][0]["function"]["arguments"] = "{}"
    elif mutation == "wrong-model":
        response["model"] = "classify"
    elif mutation == "prose":
        message["content"] = "blue"
    elif mutation == "empty":
        response["choices"] = []
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
        302 if mutation == "redirect" else 200, json=response))) as client:
        assert not tool.healthy(client, "test-only")


@pytest.mark.parametrize("failure", ["tariff", "canary"])
def test_refresh_holds_only_the_reviewed_model(tmp_path, monkeypatch, failure):
    assert "scaledown_toolcall" in PROVIDER_SLUGS
    monkeypatch.setenv("SCALEDOWN_API_KEY", "test-only")
    monkeypatch.setattr(tool, "MANIFEST_PATH", tmp_path / "scaledown_toolcall.json")
    source = tool.RATE
    monkeypatch.setattr(tool, "REVIEWED_OVERVIEW", hashlib.sha256(source.encode()).hexdigest())
    monkeypatch.setattr(tool, "fetch_html", lambda url: source)
    client_cls = httpx.Client
    seen = []
    status = 200

    def send(req):
        assert str(req.url) == tool.API_URL and req.headers["x-api-key"] == "test-only"
        assert json.loads(req.content) == tool.PROBE
        seen.append(req.url)
        return httpx.Response(status, json=reply())

    monkeypatch.setattr(tool.httpx, "Client", lambda **kw: client_cls(transport=httpx.MockTransport(send), **kw))
    legacy = tmp_path / "scaledown.json"
    legacy.write_text('{"unchanged":true}')
    healthy = {"scaledown_toolcall": tool.fetch()}
    assert _index_provider_prices(healthy) == {}
    assert _write_provider_manifests(healthy)[1] == []
    assert json.loads(tool.MANIFEST_PATH.read_text())["models"][0]["routable"] is True
    if failure == "tariff":
        source += " Additional fee."
    else:
        status = 503
    # A lost price ends the offer at once, a failed test only at the third in a row.
    on_sale = [False] if failure == "tariff" else [True, True, False]
    for expected in on_sale:
        broken = {"scaledown_toolcall": tool.fetch()}
        assert _write_provider_manifests(broken)[1] == []
        row, = json.loads(tool.MANIFEST_PATH.read_text())["models"]
        assert row["routable"] is expected and row["id"] == tool.MODEL
        assert bool(broken["scaledown_toolcall"].price_holds) is not expected
    assert len(seen) == (1 if failure == "tariff" else 4)
    assert legacy.read_text() == '{"unchanged":true}'


@pytest.fixture
def manifests(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    now = datetime.now(UTC)
    row = {**tool.row(), "model_type": "chat", "routable": True,
           "input_token_price_per_m": 50_000, "output_token_price_per_m": 0}
    companion = tmp_path / "scaledown_toolcall.json"
    raw = {"provider": "scaledown", "generated_at": now.isoformat(), "models": [row]}
    companion.write_text(json.dumps(raw))
    legacy = {**raw, "generated_at": (now - timedelta(days=90)).isoformat(),
              "models": [{**row, "id": "scaledown/classify", "upstream_id": "classify"}, row]}
    (tmp_path / "scaledown.json").write_text(json.dumps(legacy))
    return companion, raw


@pytest.mark.parametrize("reason, rebuilt", [("provider-canary-failed", True), ("awaiting-price", False)])
def test_gateway_fixture_uses_companion_only_for_refresh_holds(manifests, monkeypatch, tmp_path, reason, rebuilt):
    path, raw = manifests
    raw["models"][0].update(routable=False, routable_reason=reason)
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(provider_holds, "_PROVIDER_MODELS_DIR", tmp_path)
    monkeypatch.delitem(catalog_registry.MODEL_ENDPOINTS, ROUTE, raising=False)
    serve_committed_route(monkeypatch, tmp_path, ROUTE)
    assert (ROUTE in catalog_registry.MODEL_ENDPOINTS) is rebuilt
    assert json.loads(path.read_text()) == raw
    assert not ingest._scaledown_toolcall_manifest()


@pytest.mark.parametrize("defect", ["missing", "identity", "SKU", "extra", "price", "output", "fee", "held", "unpriced-hold", "scale"])
def test_only_direct_canary_can_publish(manifests, defect):
    path, raw = manifests
    item = raw["models"][0]
    if defect == "missing":
        path.unlink()
    else:
        if defect == "identity":
            raw["provider"] = "other"
        elif defect == "SKU":
            item["upstream_id"] = "compress"
        elif defect == "extra":
            raw["models"].append(item.copy())
        elif defect == "price":
            item["input_token_price_per_m"] += 1
        elif defect == "output":
            item["output_token_price_per_m"] = 1
        elif defect == "fee":
            item["fixed_request_price_microdollars"] = 100
        elif defect == "scale":
            raw["price_scale_to_microdollars_per_million_tokens"] = 100
        elif defect == "unpriced-hold":
            item.update(routable=False, routable_reason="price-unavailable")
            del item["input_token_price_per_m"], item["output_token_price_per_m"]
        else:
            item["routable"] = False
        path.write_text(json.dumps(raw))
    assert tool.MODEL not in ingest._authoritative_provider_model_ids("scaledown")
    assert ROUTE not in ingest._supplemental_provider_models_and_endpoints()[1]


def test_separate_freshness_and_region_scope(manifests):
    path, raw = manifests
    at = datetime.fromisoformat(raw["generated_at"])
    models, endpoints = ingest._supplemental_provider_models_and_endpoints()
    routes = ingest._apply_provider_manifest_expiry(endpoints)
    assert routes[ROUTE].catalog_is_current(at=at)
    assert not routes["scaledown/classify@scaledown/prepaid"].catalog_is_current(at=at)
    assert not _is_regular_chat_model(models[tool.MODEL])
    assert {r.id for r in routes.values() if r.model_id == tool.MODEL} == {ROUTE}
    for region in ("us-central1", "us-east4", "europe-west4", "us-west1"):
        assert provider_model_available_from_gateway_region("scaledown", tool.MODEL, region)
    for region in ("eu-west-1", "eu-west-3", "uaenorth", "australiaeast", ""):
        assert not provider_model_available_from_gateway_region("scaledown", tool.MODEL, region)
    raw["generated_at"] = "2020-01-01T00:00:00Z"
    path.write_text(json.dumps(raw))
    assert not ingest._apply_provider_manifest_expiry(endpoints)[ROUTE].catalog_is_current(at=at)


def test_each_feed_can_only_hold_its_own_models(manifests):
    path, raw = manifests
    row, = raw["models"]
    old = path.with_name("scaledown.json")
    old.write_text(json.dumps({**raw, "models": [{**row, "id": "scaledown/extract", "routable": False},
                                                  {**row, "routable": False}]}))
    assert ingest._provider_manifest_dark_model_ids()["scaledown"] == {"scaledown/extract"}
    path.write_text(json.dumps({**raw, "models": [{**row, "routable": False},
                                                  {**row, "id": "scaledown/classify", "routable": False}]}))
    assert ingest._provider_manifest_dark_model_ids()["scaledown"] == {"scaledown/extract", tool.MODEL}


def test_price_spike_auditor_checks_companion_without_accepting_other_skus(tmp_path):
    from scripts.check_price_spike import _load_provider_manifests

    row = {**tool.row(), "input_token_price_per_m": 50_000, "output_token_price_per_m": 0}
    path = tmp_path / "scaledown_toolcall.json"
    path.write_text(json.dumps({"provider": "scaledown", "models": [row]}))
    assert _load_provider_manifests(tmp_path)["scaledown/toolcall [scaledown:scaledown:toolcall]"]["completion"] == "0"
    path.write_text(json.dumps({"provider": "scaledown", "models": [{**row, "upstream_id": "classify"}]}))
    with pytest.raises(ValueError, match="exactly the native"):
        _load_provider_manifests(tmp_path)


def test_toolcall_price_hold_does_not_hold_legacy_or_vice_versa():
    endpoint = {"tr_provider_slug": "scaledown", "tag": "scaledown", "model_id": "toolcall"}
    assert _held_route({"id": tool.MODEL}, endpoint, {"scaledown_toolcall": []}) is not None
    assert _held_route({"id": tool.MODEL}, endpoint, {"scaledown": []}) is None
    assert _held_route({"id": "scaledown/extract"}, endpoint, {"scaledown_toolcall": []}) is None


@pytest.mark.parametrize(("at", "rate"), [
    ("2026-12-01T07:59:59Z", 50_000),
    ("2026-12-01T08:00:00Z", 10_000),
    ("2027-01-01T07:59:59Z", 10_000),
    ("2027-01-01T08:00:00Z", 50_000),
])
@pytest.mark.parametrize("output", [1, 500])
def test_pinned_credits_settles_real_output_for_zero(client, manifests, monkeypatch, output, at, rate):
    from trusted_router.catalog import effective_endpoint

    models, endpoints = ingest._supplemental_provider_models_and_endpoints()
    monkeypatch.setitem(catalog_registry.MODELS, tool.MODEL, models[tool.MODEL])
    monkeypatch.setitem(catalog_registry.MODEL_ENDPOINTS, ROUTE, endpoints[ROUTE])
    bypass_catalog_caches(monkeypatch)
    instant = datetime.fromisoformat(at)
    _authorize_at(monkeypatch, instant)
    endpoint = effective_endpoint(endpoints[ROUTE], at=instant)
    assert endpoint.published_prompt_price_microdollars_per_million_tokens == rate
    assert endpoint.published_completion_price_microdollars_per_million_tokens == 0
    schedule = provider_pricing_schedule("scaledown", tool.MODEL, at=instant)
    assert schedule["ends_at"] == "2027-01-01T08:00:00Z"
    assert schedule["current_period"] == ("promotion" if rate == 10_000 else "list")
    assert provider_price_microdollars("scaledown", "scaledown/classify", at=instant) is None
    assert provider_price_microdollars("other", tool.MODEL, at=instant) is None
    key = client.post("/v1/keys", headers={"x-trustedrouter-user": "toolcall@example.com"},
                      json={"name": "test"}).json()["data"]
    auth = client.post("/v1/internal/gateway/authorize", json={
        "api_key_hash": key["hash"], "model": tool.MODEL, "provider": POLICY, "region": "us-central1",
        "estimated_input_tokens": 10, "max_output_tokens": 600})
    assert auth.status_code == 200, auth.text
    selected = auth.json()["data"]
    assert selected["provider"] == "scaledown" and endpoints[ROUTE].upstream_id == "toolcall"
    _authorize_at(monkeypatch, instant + timedelta(seconds=2))
    payload = {"authorization_id": selected["authorization_id"], "actual_input_tokens": 394,
               "actual_output_tokens": output, "request_id": "toolcall-test", "elapsed_seconds": 0.5}
    settled = client.post("/v1/internal/gateway/settle", json=payload)
    assert settled.status_code == 200, settled.text
    result = settled.json()["data"]
    assert result["cost_microdollars"] == token_cost_microdollars(394, rate)
    generation = STORE.get_generation(result["generation_id"])
    assert (generation.tokens_prompt, generation.tokens_completion) == (394, output)
    repeated = client.post("/v1/internal/gateway/settle", json=payload).json()["data"]
    assert repeated["already_settled"] and repeated["generation_id"] == generation.id
