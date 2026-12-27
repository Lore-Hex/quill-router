from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from bs4 import BeautifulSoup
from fastapi import HTTPException
from fastapi.testclient import TestClient

from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
from scripts.pricing import refresh
from scripts.pricing.providers import near_ai
from scripts.pricing.refresh import PROVIDER_SLUGS
from tests import catalog_vehicles
from tests.lifecycle_clock import CATALOG_CLOCK
from tests.pinned_manifests import NEAR_AI_GLM_53_FLASH, build_manifest_rows, serve_manifest_rows
from tests.provider_holds import provider_fully_on_reviewed_hold
from trusted_router import catalog_data, provider_contracts, provider_lifecycle
from trusted_router.catalog import MODEL_ENDPOINTS, PROVIDERS
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_NO_STORE,
    PRIVACY_TIER_ZERO_RETENTION,
)
from trusted_router.catalog_ingest import _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS
from trusted_router.catalog_privacy import (
    endpoint_confidential_compute,
    endpoint_e2ee,
    endpoint_meets_privacy_requirement,
    endpoint_privacy_tier,
    endpoint_stores_content,
    endpoint_zero_data_retention,
)
from trusted_router.config import Settings
from trusted_router.provider_contracts import provider_model_operator_held
from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid
from trusted_router.routing import chat_route_endpoint_candidates
from trusted_router.routing_candidates import e2e_candidate_models


def _catalog_row(
    native_id: str,
    *,
    prompt: str = "0.00000017",
    completion: str = "0.00000035",
    cached: str = "0.000000035",
    owner: str = "nearai",
) -> dict[str, Any]:
    return {
        "id": native_id,
        "owned_by": owner,
        "context_length": 1_048_576,
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "pricing": {
            "prompt": prompt,
            "completion": completion,
            "input_cache_read": cached,
        },
    }


def _endpoints(*native_ids: str) -> dict[str, Any]:
    rows = []
    for native_id in native_ids:
        _canonical, domain = near_ai._VERIFIED_DIRECT_MODELS[native_id]
        rows.append({"domain": domain, "models": [native_id]})
    return {"endpoints": rows}


def test_near_ai_fetch_intersects_catalog_direct_registry_and_release_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: datetime(2026, 9, 5, tzinfo=UTC))
    dsv4 = "deepseek-ai/DeepSeek-V4-Flash"
    glm = "z-ai/glm-5.2"
    third_party = "openai/gpt-oss-120b"
    catalog = {
        "data": [
            _catalog_row(dsv4),
            _catalog_row(glm, prompt="0.0000014", completion="0.0000044"),
            _catalog_row(third_party, owner="third-party"),
            _catalog_row("anthropic/claude-opus-5"),
            _catalog_row("unreviewed/new-model"),
        ]
    }
    endpoint_payload = _endpoints(dsv4, glm, third_party)

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return copy.deepcopy(self.payload)

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, url: str, **_kwargs: object) -> FakeResponse:
            return FakeResponse(catalog if url == near_ai.CATALOG_URL else endpoint_payload)

    monkeypatch.setenv("NEAR_API_KEY", "test-key")
    monkeypatch.setattr(near_ai.httpx, "Client", FakeClient)
    result = near_ai.fetch()

    assert set(result.prices) == {"deepseek/deepseek-v4-flash", "z-ai/glm-5.2"}
    assert result.prices["deepseek/deepseek-v4-flash"].prompt_micro_per_m == 170_000
    assert result.prices["deepseek/deepseek-v4-flash"].completion_micro_per_m == 350_000
    assert result.prices["deepseek/deepseek-v4-flash"].tiers[0].prompt_cached_micro_per_m == 35_000
    assert near_ai._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.2"]["upstream_id"] == glm
    assert "anthropic/claude-opus-5" not in near_ai._DISCOVERED_MANIFEST_ROWS
    assert "unreviewed/new-model" not in near_ai._DISCOVERED_MANIFEST_ROWS
    assert third_party not in result.prices
    assert near_ai._DISCOVERED_MANIFEST_ROWS[third_party]["routable"] is False


def _gateway_offer() -> tuple[dict[str, Any], dict[str, Any]]:
    row = _catalog_row(near_ai.GATEWAY_MODEL, prompt="0.00000008", completion="0.0000005", cached="0.000000012")
    row["is_ready"] = True
    return row, {
        "providerType": "vllm", "ownedBy": "nearai",
        "attestationSupported": True, "verifiable": True, "isReady": True,
    }


@pytest.mark.parametrize(
    "change",
    ["none", "direct-gone", "not-ready", "third-party", "no-attestation", "no-verification",
     "wrong-model", "duplicate", "missing-cache", "not-owned"],
)
def test_near_gateway_requires_hosted_identity_and_all_prices(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    model = near_ai.GATEWAY_MODEL
    row, meta = _gateway_offer()
    if change == "not-ready":
        meta["isReady"] = False
    elif change == "third-party":
        meta["providerType"] = "third-party"
    elif change == "no-attestation":
        meta["attestationSupported"] = "true"
    elif change == "no-verification":
        meta.pop("verifiable")
    elif change == "missing-cache":
        row["pricing"].pop("input_cache_read")
    elif change == "not-owned":
        meta["ownedBy"] = "other"
    rows = [row]
    if change == "duplicate":
        rows.append(row)
    if change == "direct-gone":
        rows.append(_catalog_row("Qwen/Qwen3.8-27B"))

    def get(request: httpx.Request) -> httpx.Response:
        if str(request.url) == near_ai.CATALOG_URL:
            assert request.headers["authorization"] == "Bearer test-key"
            return httpx.Response(200, json={"data": rows})
        assert "authorization" not in request.headers
        if str(request.url) == near_ai.ENDPOINTS_URL and change == "direct-gone":
            return httpx.Response(410)
        assert str(request.url) == near_ai.GATEWAY_DETAIL_URL
        return httpx.Response(200, json={
            "modelId": "other" if change == "wrong-model" else model, "metadata": meta,
        })

    monkeypatch.setenv("NEAR_API_KEY", "test-key")
    monkeypatch.setattr(near_ai.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(get))
    if change not in {"none", "direct-gone"}:
        with pytest.raises(RuntimeError, match="empty pricing dict|missing expected models"):
            near_ai.fetch()
        assert near_ai._DISCOVERED_MANIFEST_ROWS == {}
        return
    result = near_ai.fetch()
    assert set(result.prices) == {model}
    price = result.prices[model]
    assert (price.prompt_micro_per_m, price.completion_micro_per_m) == (80_000, 500_000)
    assert price.tiers[0].prompt_cached_micro_per_m == 12_000
    assert near_ai._DISCOVERED_MANIFEST_ROWS[model]["upstream_id"] == model
    assert not provider_model_operator_held("near-ai", model)


@pytest.mark.parametrize("change", ["none", "mixed", "old-id", "duplicate", "successor", "price", "owner", "unready"])
def test_near_sage2_system_one_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str,
) -> None:
    model = "levanto/sage2"
    row: dict[str, Any] = {
        "id": model, "owned_by": "levanto", "context_length": 32768, "is_ready": True,
        "input_modalities": ["text"], "output_modalities": ["decisions"],
        "pricing": {"prompt": "0.0000001", "completion": "0.000001", "request": "0", "image": "0"},
    }
    detail: dict[str, Any] = {
        "modelId": model, "metadata": {
            "providerType": "external", "ownedBy": "levanto", "contextLength": 32768,
            "isReady": True, "attestationSupported": False,
        },
        "inputCostPerToken": {"amount": 100, "scale": 9, "currency": "USD"},
        "outputCostPerToken": {"amount": 1000, "scale": 9, "currency": "USD"},
    }
    if change == "old-id":
        row["id"] = "levanto/sage-2"
    elif change == "successor":
        row["successor_model_id"] = "levanto/sage3"
    elif change == "price":
        detail["inputCostPerToken"]["amount"] += 1
    elif change == "owner":
        detail["metadata"]["ownedBy"] = "other"
    elif change == "unready":
        row["is_ready"] = False

    rows = [row, row] if change == "duplicate" else [row]
    gateway, meta = _gateway_offer()
    if change == "mixed":
        rows.append(gateway)

    def get(request: httpx.Request) -> httpx.Response:
        if str(request.url) == near_ai.CATALOG_URL:
            assert request.headers["authorization"] == "Bearer test-key"
            return httpx.Response(200, json={"data": rows})
        assert "authorization" not in request.headers
        if str(request.url) == near_ai.GATEWAY_DETAIL_URL and change == "mixed":
            return httpx.Response(200, json={"modelId": near_ai.GATEWAY_MODEL, "metadata": meta})
        assert str(request.url) == near_ai.SAGE_DETAIL_URL
        return httpx.Response(200, json=detail)

    path = tmp_path / near_ai.MANIFEST_PATH.name
    baseline = []
    if change == "mixed":
        # Start before discovery even when the checked-in snapshot already lists Sage.
        baseline = [m for m in json.loads(near_ai.MANIFEST_PATH.read_text())["models"] if m["id"] != model]
        _assert_near_manifest(baseline)
    path.write_text(json.dumps({"provider": "near-ai", "models": baseline}))
    monkeypatch.setattr(near_ai, "MANIFEST_PATH", path)
    monkeypatch.setattr(near_ai, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setenv("NEAR_API_KEY", "test-key")
    monkeypatch.setattr(near_ai.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(get))
    if change not in {"none", "mixed"}:
        with pytest.raises(RuntimeError, match="empty pricing dict|missing expected models"):
            near_ai.fetch()
        assert not near_ai._DISCOVERED_MANIFEST_ROWS
        return
    result = near_ai.fetch()
    assert set(result.prices) == {m["id"] for m in rows}
    near_ai.write_provider_manifest(result)
    models = json.loads(path.read_text())["models"]
    manifest, = [m for m in models if m["id"] == model]
    assert all(m["routable"] is False for m in models if m["id"] not in result.prices)
    assert decision_manifest_price_is_valid(manifest)
    assert not decision_manifest_price_is_valid(dict(manifest, confidential_compute=True))
    assert not decision_manifest_price_is_valid(dict(manifest, provider_output_price_per_m=0))
    assert not decision_manifest_price_is_valid(dict(manifest, output_token_price_per_m=1))
    assert manifest["routable"] is bool(provider_contracts.NEAR_SAGE2_REGIONS)
    assert provider_model_operator_held("near-ai", model, model) is not manifest["routable"]
    assert provider_model_operator_held("near-ai", model, "levanto/sage-2")
    _, endpoints = build_manifest_rows(monkeypatch, tmp_path, "near-ai", [manifest])
    endpoint_id = "levanto/sage2@near-ai/prepaid"
    assert set(endpoints) == {endpoint_id}
    endpoint = endpoints[endpoint_id]
    assert endpoint_privacy_tier(endpoint) == catalog_data.PRIVACY_TIER_STANDARD
    assert endpoint.prompt_price_microdollars_per_million_tokens == 105_500
    assert endpoint.completion_price_microdollars_per_million_tokens == 0

    if change != "mixed":
        return
    _assert_near_manifest(models)
    # A later refresh without a Sage offer must hold the row and strip its prices.
    rows.remove(row)
    missing = near_ai.fetch()
    _, failures = refresh._write_provider_manifests({"near_ai": missing})
    assert not failures
    withdrawn = json.loads(path.read_text())["models"]
    _assert_near_manifest(withdrawn)
    assert {m["id"] for m in withdrawn if m.get("routable", True)} == {near_ai.GATEWAY_MODEL}
    held, = [m for m in withdrawn if m["id"] == model]
    assert held["routable"] is False
    assert "input_token_price_per_m" not in held
    assert "output_token_price_per_m" not in held
    confirm = near_ai.confirmed_manifest_quarantines
    assert confirm(missing, models, withdrawn) == {model}
    assert not confirm(replace(missing, source="stale_fallback"), models, withdrawn)
    assert not confirm(missing, models, [])
    assert not confirm(missing, models, [dict(held, upstream_id="other")])
    assert not confirm(missing, models, [dict(held, routable=True)])
    assert not confirm(missing, models, [dict(held, routable_reason="other")])
    rows.append(row)
    _, failures = refresh._write_provider_manifests({"near_ai": near_ai.fetch()})
    assert not failures
    restored, = [m for m in json.loads(path.read_text())["models"] if m["id"] == model]
    assert restored["routable"] is True and "routable_reason" not in restored
    assert decision_manifest_price_is_valid(restored)
    manual = json.loads(path.read_text())
    next(m for m in manual["models"] if m["id"] == model).update(
        routable=False, routable_reason="review-pending",
    )
    path.write_text(json.dumps(manual))
    rows.remove(row)
    near_ai.write_provider_manifest(near_ai.fetch())
    rows.append(row)
    near_ai.write_provider_manifest(near_ai.fetch())
    held, = [m for m in json.loads(path.read_text())["models"] if m["id"] == model]
    assert held["routable"] is False and held["routable_reason"] == "review-pending"


def test_near_external_decisions_never_inherit_private_chat_guarantees() -> None:
    model = provider_contracts.NEAR_SAGE2
    endpoint = catalog_data.ModelEndpoint(
        id=f"{model}@near-ai/prepaid", provider="near-ai", usage_type="Credits",
        model_id=model, upstream_id=model,
    )
    assert endpoint_privacy_tier(endpoint) == catalog_data.PRIVACY_TIER_STANDARD
    assert endpoint_stores_content(endpoint)
    assert endpoint_zero_data_retention(endpoint) is False
    assert endpoint_confidential_compute(endpoint) is False
    assert endpoint_e2ee(endpoint) is False
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_ZERO_RETENTION)
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)


def test_near_ai_fetch_fails_closed_on_direct_domain_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    glm = "z-ai/glm-5.2"

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return copy.deepcopy(self.payload)

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, url: str, **_kwargs: object) -> FakeResponse:
            if url == near_ai.CATALOG_URL:
                return FakeResponse({"data": [_catalog_row(glm)]})
            return FakeResponse(
                {"endpoints": [{"domain": "wrong.completions.near.ai", "models": [glm]}]}
            )

    monkeypatch.setenv("NEAR_API_KEY", "test-key")
    monkeypatch.setattr(near_ai.httpx, "Client", FakeClient)
    with pytest.raises(RuntimeError, match="empty pricing dict|missing expected models"):
        near_ai.fetch()


def test_near_ai_fetch_isolates_endpoint_without_price(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: datetime(2026, 9, 5, tzinfo=UTC))
    monkeypatch.setattr(near_ai, "_OPERATOR_HOLD_REASONS", {})
    dsv4 = "deepseek-ai/DeepSeek-V4-Flash"
    glm = "z-ai/glm-5.2"
    gemma = "google/gemma-4-31B-it"
    catalog = {"data": [_catalog_row(dsv4), _catalog_row(glm)]}
    endpoint_payload = _endpoints(dsv4, glm, gemma)

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return copy.deepcopy(self.payload)

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            return None

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, url: str, **_kwargs: object) -> FakeResponse:
            return FakeResponse(catalog if url == near_ai.CATALOG_URL else endpoint_payload)

    monkeypatch.setenv("NEAR_API_KEY", "test-key")
    monkeypatch.setattr(near_ai.httpx, "Client", FakeClient)

    manifest = tmp_path / "near-ai.json"
    old = json.loads(near_ai.MANIFEST_PATH.read_text())
    old["models"] = [row for row in old["models"] if row["upstream_id"] in {dsv4, glm, gemma}]
    for row in old["models"]:
        row.pop("routable", None)
        row.pop("routable_reason", None)
    manifest.write_text(json.dumps(old))
    monkeypatch.setattr(near_ai, "MANIFEST_PATH", manifest)
    result = near_ai.fetch()
    assert set(result.prices) == {"deepseek/deepseek-v4-flash", "z-ai/glm-5.2"}
    near_ai.write_provider_manifest(result)
    published = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert published["google/gemma-4-31b-it"]["routable"] is False
    assert published["google/gemma-4-31b-it"]["routable_reason"] == "price-unavailable"
    assert "input_token_price_per_m" not in published["google/gemma-4-31b-it"]
    assert published["deepseek/deepseek-v4-flash"].get("routable", True)
    assert near_ai.MANIFEST_STALE_FALLBACK is True
    assert near_ai.INCLUDE_IN_PRICE_INDEX is True


def test_near_ai_manifest_preserves_attestation_holds_after_price_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from scripts.pricing.base import ModelPrice, ProviderPricingResult

    model = "qwen/qwen3.8-27b"
    path = tmp_path / "near-ai.json"
    path.write_text(json.dumps({"models": [{"id": model}]}))
    monkeypatch.setattr(near_ai, "MANIFEST_PATH", path)
    monkeypatch.setattr(near_ai, "_DISCOVERED_MANIFEST_ROWS", {model: {"id": model, "routable": True}})
    result = ProviderPricingResult(slug="near-ai", prices={model: ModelPrice(100, 200)}, source="api", fetched_url=near_ai.CATALOG_URL)
    near_ai.write_provider_manifest(result)
    row = json.loads(path.read_text())["models"][0]
    assert row["routable"] is False
    assert row["routable_reason"] == "attestation-tcb-out-of-date"


def test_near_ai_parser_rejects_bad_money_and_untrusted_endpoint_shapes() -> None:
    assert near_ai._microdollars_per_million_from_per_token("0.00000017") == 170_000
    assert near_ai._microdollars_per_million_from_per_token("NaN") is None
    assert near_ai._microdollars_per_million_from_per_token("-1") is None
    with pytest.raises(RuntimeError, match="unexpected shape"):
        near_ai._direct_domains({"endpoints": "not-a-list"})
    assert (
        near_ai._direct_domains(
            {"endpoints": [{"domain": "ATTACKER.completions.near.ai", "models": ["z-ai/glm-5.2"]}]}
        )
        == {}
    )


def _assert_near_manifest(rows: list[dict[str, Any]]) -> None:
    # Only the reviewed chat workloads are attested. External Sage discovery
    # is optional and must never expand that set or inherit its guarantees.
    by_id = {row["id"]: row for row in rows}
    assert len(by_id) == len(rows)
    sage = by_id.pop(provider_contracts.NEAR_SAGE2, None)
    assert {key: row["upstream_id"] for key, row in by_id.items()} == {
        canonical: native for native, (canonical, _) in near_ai._REVIEWED_MODELS.items()
    }
    if sage is not None:
        assert sage["upstream_id"] == provider_contracts.NEAR_SAGE2
        assert sage["model_type"] == "decision" and sage["endpoints"] == ["decide"]
        assert sage["confidential_compute"] is False
        priced = "input_token_price_per_m" in sage or "output_token_price_per_m" in sage
        if priced:
            assert decision_manifest_price_is_valid(sage)
        if not priced or not provider_contracts.NEAR_SAGE2_REGIONS:
            assert sage["routable"] is False


@pytest.mark.live_catalog
def test_near_ai_is_attested_prepaid_only_and_its_catalog_follows_the_manifest() -> None:
    provider = PROVIDERS["near-ai"]
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.stores_content is False
    assert provider.provider_zero_data_retention is True
    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is True
    assert provider.provider_headquarters_country == "US"
    assert provider.provider_policy_url == "https://near.ai/"
    assert "the pinned worker" in provider.provider_policy
    assert "separated by workspace" in provider.provider_policy
    assert "not NEAR AI's Incognito or Attested Third-Party routes" in provider.provider_policy
    assert "not account, billing or operational metadata" in provider.provider_policy
    assert "section 7.2" in provider.provider_policy

    raw = json.loads(near_ai.MANIFEST_PATH.read_text(encoding="utf-8"))
    _assert_near_manifest(raw["models"])
    # The catalog serves exactly the manifest's routable, unretired rows that no
    # operator hold keeps dark, which may be none: whether NEAR AI still lists one
    # is a provider_health check.
    endpoints = [
        endpoint
        for endpoint in catalog_vehicles.registry_endpoints().values()
        if endpoint.provider == "near-ai"
    ]
    assert {endpoint.model_id for endpoint in endpoints} == {
        row["id"] for row in raw["models"]
        if row.get("routable") is not False
        and not provider_lifecycle.provider_model_retired("near-ai", row["id"], at=CATALOG_CLOCK)
        and not provider_model_operator_held("near-ai", row["id"])
    }


def test_near_ai_only_exact_gateway_model_is_eligible() -> None:
    model = "z-ai/glm-5.3-flash"
    assert not provider_model_operator_held("near-ai", model, model)
    for other in ("z-ai/glm-5.2", "openai/gpt-oss-120b", "unreviewed"):
        assert provider_model_operator_held("near-ai", other)
        assert provider_model_operator_held("near-ai", model, other)
        assert provider_model_operator_held("near-ai", other, model)


@pytest.mark.parametrize(
    ("gateway_region", "available"),
    [
        ("us-central1", True),
        ("us-east4", True),
        ("europe-west4", True),
        ("us-west1", True),
        ("aws-eu-west-1", False),
        ("aws-eu-west-3", False),
        ("eu-west-1", False),
        ("eu-west-3", False),
        ("azure-uaenorth", False),
        ("azure-australiaeast", False),
        ("uaenorth", False),
        ("australiaeast", False),
    ],
)
def test_near_ai_glm_53_flash_routes_only_from_gcp_gateways(
    gateway_region: str, available: bool,
) -> None:
    # Only GCP carries the attested v4 helper; rotating credentials is not
    # enough to admit AWS or Azure.
    assert provider_contracts.EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL[
        ("near-ai", "z-ai/glm-5.3-flash")
    ] == frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
    assert provider_contracts.provider_model_available_from_gateway_region(
        "near-ai", "z-ai/glm-5.3-flash", gateway_region,
    ) is available
    assert provider_contracts.provider_model_available_from_gateway_region(
        "near-ai", "levanto/sage2", gateway_region,
    ) is available


def test_near_ai_routes_are_attested_prepaid_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Routes the catalog's own ingestion builds from a pinned NEAR AI row.
    _models, built = build_manifest_rows(monkeypatch, tmp_path, "near-ai", [NEAR_AI_GLM_53_FLASH])
    endpoints = list(built.values())
    assert endpoints
    assert {endpoint.usage_type for endpoint in endpoints} == {"Credits"}
    assert all(not endpoint.is_byok for endpoint in endpoints)
    assert all(
        endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
        for endpoint in endpoints
    )
    assert all(
        endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_ZERO_RETENTION)
        for endpoint in endpoints
    )
    assert all(
        endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_NO_STORE)
        for endpoint in endpoints
    )
    assert all(not endpoint_stores_content(endpoint) for endpoint in endpoints)
    assert all(endpoint_zero_data_retention(endpoint) is True for endpoint in endpoints)


@pytest.mark.provider_health
def test_near_ai_serves_a_verified_model() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    if provider_fully_on_reviewed_hold("near-ai"):
        pytest.skip("every NEAR AI route is on a reviewed hold (provider_contracts)")
    assert any(endpoint.provider == "near-ai" for endpoint in MODEL_ENDPOINTS.values())


@pytest.mark.parametrize("expired", [False, True])
def test_near_ai_satisfies_scoped_zdr_and_e2e_only_with_fresh_catalog_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, expired: bool,
) -> None:
    model_id = "z-ai/glm-5.3-flash"
    # NEAR AI's route built from a pinned row, whatever NEAR AI lists today.
    # Exercise routing policy independently of the manifest's refresh age,
    # judged on the catalog's own clock. Expired evidence must still fail
    # closed, even for a pinned E2E provider.
    serve_manifest_rows(monkeypatch, tmp_path, "near-ai", [NEAR_AI_GLM_53_FLASH])
    # NEAR AI's route is the model's only route here. Another host's (today
    # Privatemode's, which the hourly refresh holds for a day whenever
    # Privatemode refuses the model) must not decide what this test sees.
    for other_id, other in list(MODEL_ENDPOINTS.items()):
        if other.model_id == model_id and other.provider != "near-ai":
            monkeypatch.delitem(MODEL_ENDPOINTS, other_id)
    endpoint = MODEL_ENDPOINTS[f"{model_id}@near-ai/prepaid"]
    monkeypatch.setitem(
        MODEL_ENDPOINTS, endpoint.id,
        replace(
            endpoint,
            catalog_valid_until=catalog_data._utc_now() + timedelta(days=-1 if expired else 1),
        ),
    )
    # Expired evidence takes the model off the E2E ladder as well.
    e2e_ids = {model.id for model in e2e_candidate_models(limit=100)}
    assert (model_id in e2e_ids) is not expired
    # Fresh catalog evidence alone does not grant measured gateway admission.
    assert model_id not in {m.id for m in e2e_candidate_models(limit=100, require_gateway_admission=True)}

    settings = Settings(environment="test")
    request = {
        "model": model_id,
        "provider": {"only": ["near-ai"], "min_privacy": "e2e"},
    }
    if expired:
        with pytest.raises(HTTPException) as exc_info:
            chat_route_endpoint_candidates(request, settings)
        assert exc_info.value.status_code == 400
    else:
        e2e = chat_route_endpoint_candidates(request, settings)
        assert {endpoint.provider for _model, endpoint in e2e} == {"near-ai"}

    for provider_filter in (
        {
            "only": ["near-ai"], "allow_fallbacks": False, "usage": "credits",
            "data_collection": "deny", "min_privacy": "confidential",
        },
        {"only": ["near-ai"], "min_privacy": "zdr"},
        {"only": ["near-ai"], "min_privacy": "no_store"},
        {"only": ["near-ai"], "data_collection": "deny", "min_privacy": "e2e"},
    ):
        request = {"model": model_id, "provider": provider_filter}
        if expired:
            with pytest.raises(HTTPException) as exc_info:
                chat_route_endpoint_candidates(request, settings)
            assert exc_info.value.status_code == 400
        else:
            candidates = chat_route_endpoint_candidates(request, settings)
            assert [endpoint.id for _model, endpoint in candidates] == [
                "z-ai/glm-5.3-flash@near-ai/prepaid"
            ]
            assert all(endpoint_zero_data_retention(endpoint) is True for _model, endpoint in candidates)


@pytest.mark.parametrize("zdr", [None, False])
def test_near_ai_attestation_alone_does_not_imply_zdr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, zdr: bool | None,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "near-ai", [NEAR_AI_GLM_53_FLASH])
    monkeypatch.setitem(PROVIDERS, "near-ai", replace(
        PROVIDERS["near-ai"], stores_content=True, provider_zero_data_retention=zdr,
    ))
    endpoint = MODEL_ENDPOINTS["z-ai/glm-5.3-flash@near-ai/prepaid"]
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_ZERO_RETENTION)
    assert not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_NO_STORE)
    for privacy in ("confidential", "e2e", "e2ee", "max", "maximum"):
        with pytest.raises(HTTPException) as exc_info:
            chat_route_endpoint_candidates({
                "model": endpoint.model_id,
                "provider": {"only": ["near-ai"], "min_privacy": privacy, "allow_fallbacks": False},
            }, Settings(environment="test"))
        assert exc_info.value.status_code == 400


def test_near_ai_public_metadata_has_zdr_and_links_to_scoped_evidence(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "near-ai", [NEAR_AI_GLM_53_FLASH])
    providers = {row["id"]: row for row in client.get("/v1/providers").json()["data"]}
    provider = providers["near-ai"]
    assert provider["provider_zero_data_retention"] is True
    assert provider["stores_content"] is False
    assert provider["provider_e2ee"] is True
    assert provider["provider_policy_url"] == "https://near.ai/"
    zdr = client.get("/v1/endpoints/zdr").json()["data"]
    assert "near-ai" in {row["provider"] for row in zdr}

    endpoints = client.get("/v1/models/z-ai/glm-5.3-flash/endpoints").json()["data"]
    endpoint = next(row for row in endpoints if row["endpoint_id"] == "z-ai/glm-5.3-flash@near-ai/prepaid")
    assert endpoint["trustedrouter"]["provider_zero_data_retention"] is True
    assert endpoint["trustedrouter"]["provider_e2ee"] is True

    soup = BeautifulSoup(client.get("/providers").text, "html.parser")
    card = soup.select_one('[data-provider-id="near-ai"]')
    assert card is not None
    assert card.select_one('[data-privacy="confidential"]') is not None
    assert card.select_one('[data-privacy="zdr"]') is not None
    detail = client.get("/providers/near-ai")
    assert detail.status_code == 200
    assert "Private TEE routes" in detail.text
    assert "https://near.ai/terms-of-service" in detail.text
    assert "https://near.ai/privacy-policy" in detail.text
    assert "https://near.ai/near-ai-data-processing-agreement-for-customers" in detail.text
    assert "https://docs.near.ai/cloud/verification" in detail.text
    assert "https://near.ai/models/z-ai/glm-5.3-flash" in detail.text
    assert "https://near.ai/sovereign-compute" in detail.text
    assert "experimental/direct-completions" not in detail.text
    assert "Bring your own NEAR AI key" not in detail.text


def test_near_ai_hourly_refresh_secret_and_authority_wiring_are_complete() -> None:
    discoverable = {
        slug: (url, env_names, normalize)
        for slug, url, env_names, normalize in _DISCOVERABLE_MANIFEST_PROVIDERS
    }
    url, env_names, normalize = discoverable["near-ai"]
    assert url == near_ai.CATALOG_URL
    assert env_names == ("NEAR_API_KEY",)
    expected = None if provider_lifecycle.provider_model_retired(
        "near-ai", "deepseek/deepseek-v4-flash", at=CATALOG_CLOCK,
    ) else "deepseek/deepseek-v4-flash"
    assert normalize("deepseek-ai/DeepSeek-V4-Flash") == expected
    assert normalize("unreviewed/model") is None
    assert "near_ai" in PROVIDER_SLUGS
    assert "near-ai" in _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS

    root = Path(__file__).resolve().parents[1]
    secrets = (root / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text(encoding="utf-8")
    assert 'ensure_secret_from_env_file "NEAR_API_KEY" "trustedrouter-near-ai-api-key"' in secrets
    assert 'grant_tr_deploy_secret_access "trustedrouter-near-ai-api-key"' in secrets
    assert "NEAR_API_KEY:trustedrouter-near-ai-api-key" in workflow
