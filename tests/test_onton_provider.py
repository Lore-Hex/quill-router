from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from scripts.pricing.providers import onton
from trusted_router.provider_contract import PROVIDER_CATALOG_V2_EXAMPLE
from trusted_router.provider_contracts import (
    ONTON_INTRO_MODELS,
    ONTON_NEURAL,
    STEALTH_ELIZA_QUARK,
    provider_model_available_from_gateway_region,
    provider_model_operator_held,
)


def _catalog(*models):
    doc = copy.deepcopy(PROVIDER_CATALOG_V2_EXAMPLE)
    doc["provider"].update(id="onton", regions=["us-west-2"])
    template = doc["data"][0]
    template.update(owned_by="onton", context_length=262144, max_output_tokens=262144)
    template["pricing"].update(input="0.00", output="0.00")
    template["capabilities"].update(tools=False, structured_output=False)
    doc["data"] = [dict(template, id=model) for model in models]
    return doc


@pytest.mark.parametrize("version", ["2.0", "2.1"])
def test_discovers_new_native_id_without_granting_eligibility(version):
    doc = _catalog("onton/ontology", "onton/next")
    doc["contract_version"] = version
    prices, rows = onton.discover(doc)
    assert set(rows) == set(prices) == {"onton/ontology", "onton/next"}
    assert rows["onton/next"]["upstream_id"] == "onton/next"
    assert rows["onton/next"]["routable_reason"] == "review-pending"
    assert all(not row["routable"] for row in rows.values())
    assert "mailto:" not in json.dumps(rows)


def test_accepts_only_known_checker_revision_and_keeps_strict_v2_validation():
    doc = _catalog("onton/ontology")
    doc["contract_version"] = "6ff045974749f13d2425f0bbfa004978b0eb4192e5f82c9a56c653533ef4ff1a"
    model = doc["data"][0]
    model.update(input_modalities=["text", "image", "file"], endpoints=["chat/completions", "responses"])
    model["capabilities"].update(tools=True, structured_output=True, reasoning=True)
    original = copy.deepcopy(doc)
    _, rows = onton.discover(doc)
    assert doc == original
    assert set(rows) == {"onton/ontology"}
    row = rows["onton/ontology"]
    assert row["input_modalities"] == row["output_modalities"] == ["text"]
    assert row["endpoints"] == ["chat/completions"]
    assert row["supported_features"] == ["chat", "completion"]
    assert not row["routable"]
    assert row["routable_reason"] == "provider-route-unavailable"
    model["reliability"]["completion_timeout_seconds"] = 901
    with pytest.raises(RuntimeError, match="completion_timeout_seconds"):
        onton.discover(doc)


@pytest.mark.parametrize("failure", ["no_text", "no_stream"])
def test_rejects_incompatible_upstream_chat(failure):
    doc = _catalog("onton/ontology")
    if failure == "no_text":
        doc["data"][0]["input_modalities"] = ["image"]
    else:
        doc["data"][0]["capabilities"]["streaming"] = False
    with pytest.raises(RuntimeError, match="text input and upstream streaming"):
        onton.discover(doc)


def test_rejects_unknown_contract_hash_and_unapproved_free_feed():
    doc = _catalog("onton/ontology")
    doc["contract_version"] = "f" * 64
    with pytest.raises(RuntimeError, match="contract_version"):
        onton.discover(doc)
    with pytest.raises(RuntimeError, match="all prices are zero"):
        onton.discover(_catalog("onton/unknown"))
    with pytest.raises(RuntimeError, match="namespace"):
        onton.discover(_catalog("onton/ontology", "other/ontology"))


@pytest.mark.parametrize(("field", "value"), [
    ("input", "0.01"), ("output", "1"), ("minimum_request", "0.05"),
    ("cached_input", "0.01"), ("cache_write", "0.01"),
    ("currency", "EUR"), ("unit", "per_token"), ("input", None),
])
def test_intro_requires_exact_zero_prices(field, value):
    doc = _catalog("onton/ontology")
    doc["data"][0]["pricing"][field] = value
    if field == "cached_input":
        doc["data"][0]["capabilities"]["prompt_caching"] = True
    with pytest.raises(RuntimeError):
        onton.discover(doc)


def test_neural_credits_only_open_route():
    from trusted_router import catalog_privacy as privacy
    from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS, PROVIDERS

    assert ONTON_INTRO_MODELS == {"onton/ontology", "onton/ontology-neural"}
    assert not set(MODELS).intersection(ONTON_INTRO_MODELS)
    assert PROVIDERS["onton"].internal_only
    assert {ep.id for ep in MODEL_ENDPOINTS.values() if ep.provider in {"onton", "stealth"}} == {
        "stealth/eliza-quark@stealth/prepaid"
    }
    ep = MODEL_ENDPOINTS["stealth/eliza-quark@stealth/prepaid"]
    model = MODELS[STEALTH_ELIZA_QUARK]
    assert model.name == "Eliza Quark" and model.provider == "stealth"
    assert "onton" not in repr((model, ep)).lower()
    assert ep.usage_type == "Credits" and ep.upstream_id == model.upstream_id == STEALTH_ELIZA_QUARK
    assert ep.catalog_valid_until is not None
    assert ep.supported_parameters == ("max_tokens",)
    assert privacy.endpoint_privacy_tier(ep) == privacy.PRIVACY_TIER_STANDARD
    for floor in (privacy.PRIVACY_TIER_ZERO_RETENTION, privacy.PRIVACY_TIER_CONFIDENTIAL, privacy.PRIVACY_TIER_TRUSTED):
        assert not privacy.endpoint_meets_privacy_requirement(ep, floor)
    for region in ("us-central1", "us-east4", "europe-west4", "us-west1"):
        assert provider_model_available_from_gateway_region("stealth", STEALTH_ELIZA_QUARK, region)
    for region in ("", "eu-west-1", "eu-west-3", "uaenorth", "australiaeast"):
        assert not provider_model_available_from_gateway_region("stealth", STEALTH_ELIZA_QUARK, region)
    assert provider_model_operator_held("onton", "onton/ontology", ONTON_NEURAL)
    assert provider_model_operator_held("onton", ONTON_NEURAL, "onton/ontology")
    assert provider_model_operator_held("stealth", STEALTH_ELIZA_QUARK, ONTON_NEURAL)
    provider = PROVIDERS["stealth"]
    assert not provider.internal_only
    assert not provider.supports_byok and not provider.provider_zero_data_retention
    assert not provider.provider_confidential_compute and not provider.provider_e2ee


def test_only_preview_is_public(client):
    for path in ("/providers/stealth", "/models/stealth/eliza-quark",
                 "/v1/models/stealth/eliza-quark/endpoints", "/v1/providers", "/v1/models"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "stealth" in response.text.lower(), path
        assert "onton/ontology" not in response.text.lower(), path
        assert '"onton"' not in response.text.lower(), path
        assert "/providers/onton" not in response.text.lower(), path
    for path in ("/providers/onton", "/models/onton/ontology-neural"):
        assert client.get(path, follow_redirects=False).status_code == 404, path
    # /endpoints returns an empty list for unknown models.
    assert client.get("/v1/models/onton/ontology-neural/endpoints").json() == {"data": []}
    assert client.get("/v1/models/changes", params={"model": ONTON_NEURAL}).json() == {"data": []}


def test_sponsored_price_and_policy_are_visible(client):
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.seo_catalog import _endpoint_price_range

    sponsored = MODEL_ENDPOINTS[STEALTH_ELIZA_QUARK + "@stealth/prepaid"]
    for field in ("prompt_price_microdollars_per_million_tokens", "completion_price_microdollars_per_million_tokens"):
        assert _endpoint_price_range([sponsored], field) == "$0/1M"
    page = client.get("/providers/stealth").text
    assert page.count("$0/1M") >= 2
    assert "<dt>Input and output / 1M</dt><dd>$0</dd>" in page
    assert ">Eliza Quark</a>" in page
    assert "https://www.iubenda.com/privacy-policy/77537026/full-legal" in page
    redirect = client.get("/models/stealth/red-dolphin", follow_redirects=False)
    assert redirect.status_code == 301
    for model in (STEALTH_ELIZA_QUARK, "stealth/red-dolphin"):
        endpoint, = client.get(f"/v1/models/{model}/endpoints").json()["data"]
        assert endpoint["endpoint_id"] == STEALTH_ELIZA_QUARK + "@stealth/prepaid"
        assert endpoint["pricing"] == {"prompt": "0", "completion": "0"}


@pytest.mark.parametrize("model", [STEALTH_ELIZA_QUARK, "stealth/red-dolphin"])
def test_sponsored_request_does_not_debit_credits(client, inference_key, model):
    from tests.test_settle_endpoint_missing_here import _terminal
    from trusted_router.storage import STORE

    key = STORE.get_key_by_raw(inference_key)
    money = STORE.credit_money[key.workspace_id]
    before = money.total_usage_microdollars, money.reserved_microdollars
    authorization = client.post("/internal/gateway/authorize", json={
        "api_key_lookup_hash": key.lookup_hash, "model": model, "region": "us-central1",
        "provider": {"only": ["stealth"], "usage": "credits", "allow_fallbacks": False},
        "estimated_input_tokens": 1_000, "max_output_tokens": 200, "idempotency_key": "sponsored",
    })
    assert authorization.status_code == 200, authorization.text
    auth = authorization.json()["data"]
    response = _terminal(
        client, auth, model_id=STEALTH_ELIZA_QUARK,
        endpoint_id=STEALTH_ELIZA_QUARK + "@stealth/prepaid",
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["cost_microdollars"] == 0
    assert (money.total_usage_microdollars, money.reserved_microdollars) == before


def test_red_dolphin_is_a_request_alias_but_prior_settlements_keep_their_price(client):
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
    from trusted_router.model_aliases import canonical_router_model_id
    from trusted_router.routes.internal import gateway

    old = "stealth/red-dolphin"
    old_id = old + "@stealth/prepaid"
    assert old not in MODELS and old_id not in MODEL_ENDPOINTS
    assert canonical_router_model_id(old) == STEALTH_ELIZA_QUARK
    assert client.get("/models/" + old).url.path == "/models/" + STEALTH_ELIZA_QUARK
    endpoint = gateway._endpoint_for_id_compat(old_id)
    assert endpoint.id == old_id and endpoint.upstream_id == endpoint.model_id == old
    assert gateway._model_for_authorized_endpoint(endpoint).id == old
    assert gateway._endpoint_cost_microdollars(
        endpoint, 10_000, 2_000, effective_at=datetime.now(UTC), service_tier=None
    ) == 120
    assert gateway._endpoint_for_id_compat(old + "@stealth/byok") is None


def test_neural_intro_does_not_accept_invalid_prices_or_extend_freshness():
    from trusted_router.provider_manifest_policy import (
        EXPIRED_PROVIDER_MANIFEST,
        provider_manifest_valid_until,
    )

    manifest = json.loads(onton.MANIFEST_PATH.read_text())
    generated = datetime.fromisoformat(manifest["generated_at"])
    assert provider_manifest_valid_until("onton", manifest) == generated + timedelta(days=14)
    assert provider_manifest_valid_until("lyber", manifest) == EXPIRED_PROVIDER_MANIFEST
    row = next(row for row in manifest["models"] if row["id"] == ONTON_NEURAL)
    for key, value in (
        ("input_token_price_per_m", False), ("output_token_price_per_m", None),
        ("input_token_price_per_m", 0.0), ("output_token_price_per_m", 1),
        ("price_tiers", []), ("cached_input_token_price_per_m", 0),
        ("upstream_id", "onton/ontology"), ("id", "onton/next"),
    ):
        bad = {**manifest, "models": [{**row, key: value}]}
        assert provider_manifest_valid_until("onton", bad) == EXPIRED_PROVIDER_MANIFEST


def test_refresh_and_provider_sponsored_rate(monkeypatch, tmp_path):
    from trusted_router import billing_snapshot, catalog_ingest
    from trusted_router.routes.internal import gateway

    def fetch(url, *, extra_headers, follow_redirects):
        assert url == onton.BASE_URL + "/models"
        assert extra_headers == {"Authorization": "Bearer test-key"} and not follow_redirects
        return _catalog(*sorted(ONTON_INTRO_MODELS))

    monkeypatch.setenv("ONTON_API_KEY", "test-key")
    monkeypatch.setattr(onton, "fetch_catalog_json", fetch)
    monkeypatch.setattr(onton, "MANIFEST_PATH", tmp_path / "onton.json")
    monkeypatch.setattr(onton, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(onton, "UPSTREAM_ID_MAP", {})
    from scripts.pricing import refresh

    result = onton.fetch()
    assert not result.include_in_price_index
    assert refresh._result_slug_for_provider("stealth", STEALTH_ELIZA_QUARK) == "onton"
    assert refresh._result_slug_for_provider("onton", ONTON_NEURAL) == "onton"
    assert not result.include_in_price_index
    onton.write_provider_manifest(result)
    manifest = json.loads(onton.MANIFEST_PATH.read_text())
    assert {row["id"] for row in manifest["models"]} == ONTON_INTRO_MODELS
    assert {row["id"]: row.get("routable_reason") for row in manifest["models"]} == {
        "onton/ontology": "provider-route-unavailable",
        "onton/ontology-neural": None,
    }
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    assert set(catalog_ingest._supplemental_provider_models_and_endpoints()[1]) == {"stealth/eliza-quark@stealth/prepaid"}

    for row in manifest["models"]:
        assert row["routable"] == (row["id"] == ONTON_NEURAL)
        assert row["input_token_price_per_m"] == row["output_token_price_per_m"] == 0
        row["routable"] = True
        row.pop("routable_reason", None)
    onton.MANIFEST_PATH.write_text(json.dumps(manifest))
    _, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    # Even an erroneous routable flag cannot turn the base ID into an alias.
    assert set(endpoints) == {"stealth/eliza-quark@stealth/prepaid"}
    at = datetime.now(UTC)
    for ep in endpoints.values():
        assert ep.upstream_id == ep.model_id
        assert ep.input_modalities == ("text",)
        assert not {"tools", "tool_choice", "response_format", "structured_outputs"} & set(ep.supported_parameters)
        assert ep.prompt_price_microdollars_per_million_tokens == 0
        assert ep.completion_price_microdollars_per_million_tokens == 0
        eligible = billing_snapshot.Eligibility()
        snapshot = billing_snapshot.build_snapshot([ep], eligible)
        usage = billing_snapshot.RawUsage(input_tokens=10_000, output_tokens=2_000)
        frozen = billing_snapshot.evaluate(snapshot, ep.id, usage, eligible)
        sync = gateway._endpoint_cost_microdollars(ep, 10_000, 2_000, effective_at=at, service_tier=None)
        assert frozen.charge_micro == sync == 0
    neural = next(row for row in manifest["models"] if row["id"] == "onton/ontology-neural")
    for field, bad in (
        ("input_token_price_per_m", 1), ("output_token_price_per_m", 1),
        ("lifecycle_status", "deprecated"), ("features", ["tools"]),
        ("upstream_id", "onton/ontology"), ("input_modalities", ["text", "image"]),
        ("supported_features", ["chat", "structured_outputs"]), ("supported_parameters", ["tools"]),
    ):
        onton.MANIFEST_PATH.write_text(json.dumps({"provider": "onton", "models": [{**neural, field: bad}]}))
        assert not catalog_ingest._supplemental_provider_models_and_endpoints()[1]
