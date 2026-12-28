"""Tinfoil's qwen-embed-text (Qwen3-Embedding-0.6B) is routed under its own ID.

qwen/qwen3-embedding-0.6b already routes to non-confidential hosts whose
serving stack (weights revision, precision, pooling, context cap) is not
verifiably the same as Tinfoil's enclave. Embedding routing falls back across
every host of one ID unless the request sets a privacy floor, so sharing that
ID would let one index silently mix vectors from both. The Tinfoil route gets
qwen/qwen3-embedding-0.6b-tinfoil, and each ID keeps to its own hosts.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import tinfoil
from tests.pinned_manifests import CONFIDENTIAL_MEDIA_ROUTES, serve_manifest_rows
from tests.provider_holds import committed_row
from tests.test_decide_models import _assert_no_financial_side_effects, _authorize
from trusted_router import catalog, provider_lifecycle
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    ModelEndpoint,
)
from trusted_router.config import Settings
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.provider_contracts import provider_model_available_from_gateway_region
from trusted_router.request_capabilities import endpoint_capabilities
from trusted_router.routing import embeddings_route_endpoint_candidates
from trusted_router.token_auction.offerable import offerable_pairs

MODEL, NATIVE = "qwen/qwen3-embedding-0.6b-tinfoil", "qwen-embed-text"
SHARED = "qwen/qwen3-embedding-0.6b"
# Tinfoil drops nomic-embed-text at this instant; its successor must stay.
NOMIC_CUTOFF = datetime(2026, 12, 15, tzinfo=UTC)


# Tinfoil's public feed row (https://inference.tinfoil.sh/v1/models, 2026-12-09).
FEED_ROW = {
    "id": NATIVE, "name": "Qwen3 Embedding 0.6B", "object": "model", "owned_by": "tinfoil",
    "type": "embedding", "endpoints": ["/v1/embeddings"], "context_window": 4096,
    "multimodal": False, "reasoning": False, "tool_calling": False,
    "pricing": {"inputTokenPricePer1M": 0.02, "outputTokenPricePer1M": 0, "requestPrice": 0},
}
(PINNED,) = [row for provider, row in CONFIDENTIAL_MEDIA_ROUTES if row["id"] == MODEL]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The reviewed route, whatever the hourly refresh lists this hour.
    serve_manifest_rows(monkeypatch, tmp_path, "tinfoil", [PINNED])


def test_refresh_lists_the_feed_row_under_its_own_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "tinfoil.json"
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [FEED_ROW]})
    result = tinfoil.fetch()
    assert result.prices[MODEL].tiers[0].prompt_micro_per_m == 20_000
    assert tinfoil.UPSTREAM_ID_MAP[MODEL] == NATIVE
    tinfoil.write_provider_manifest(result)
    (row,) = json.loads(path.read_text())["models"]
    assert row == PINNED
    # The committed manifest carries the same row (until the refresh moves on).
    committed = committed_row("tinfoil", MODEL)
    assert committed is None or {k: committed.get(k) for k in ("id", "upstream_id", "model_type")} == {
        "id": MODEL, "upstream_id": NATIVE, "model_type": "embedding",
    }


@pytest.mark.usefixtures("served")
def test_every_route_of_the_tinfoil_id_is_confidential() -> None:
    model = catalog.MODELS[MODEL]
    assert model.supports_embeddings and not model.supports_chat
    endpoints = catalog.endpoints_for_model(MODEL)
    assert {(e.provider, e.usage_type, e.upstream_id) for e in endpoints} == {
        ("tinfoil", "Credits", NATIVE), ("tinfoil", "BYOK", NATIVE),
    }
    for endpoint in endpoints:
        assert catalog.endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
        assert endpoint_capabilities(model, endpoint)["confidential"] is True
        for floor in (PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED):
            assert gateway_supports_floor(endpoint, {floor})


@pytest.mark.usefixtures("served")
def test_the_two_ids_never_share_a_host() -> None:
    settings = Settings(environment="test")
    # Fallbacks on and no privacy floor: the widest pool a request can get.
    pool = embeddings_route_endpoint_candidates({"model": MODEL}, settings)
    assert pool and {e.provider for _, e in pool} == {"tinfoil"}
    assert {e.upstream_id for _, e in pool} == {NATIVE}
    if SHARED in catalog.MODELS:
        shared = embeddings_route_endpoint_candidates({"model": SHARED}, settings)
        assert all(e.provider != "tinfoil" and e.upstream_id != NATIVE for _, e in shared)


@pytest.mark.usefixtures("served")
def test_pool_never_offers_the_embedding_route() -> None:
    # Pool grants run as chat completions; the gateway admits this identity
    # for embeddings only because the control plane never offers it.
    assert all(pair.model != MODEL for pair in offerable_pairs())


@pytest.mark.usefixtures("served")
def test_the_route_keeps_serving_after_nomic_retires(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(provider_lifecycle.LIFECYCLE_CLOCK_OVERRIDE_ENV, NOMIC_CUTOFF.strftime("%Y-%m-%dT%H:%M:%SZ"))
    nomic = "nomic-ai/nomic-embed-text"
    for usage_type, suffix in (("Credits", "prepaid"), ("BYOK", "byok")):
        endpoint_id = f"{nomic}@tinfoil/{suffix}"
        monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint_id, ModelEndpoint(
            id=endpoint_id, model_id=nomic, provider="tinfoil", usage_type=usage_type, upstream_id="nomic-embed-text",
        ))
    assert catalog.endpoints_for_model(nomic) == []
    endpoints = catalog.endpoints_for_model(MODEL)
    assert {e.usage_type for e in endpoints} == {"Credits", "BYOK"}
    assert all(catalog.endpoint_meets_privacy_requirement(e, PRIVACY_TIER_CONFIDENTIAL) for e in endpoints)
    pool = embeddings_route_endpoint_candidates(
        {"model": MODEL, "provider": {"min_privacy": "confidential"}}, Settings(environment="test"),
    )
    assert {e.provider for _, e in pool} == {"tinfoil"}
    # The refresh keeps publishing it once Tinfoil's feed drops nomic's row too.
    monkeypatch.setattr(tinfoil, "_DISCOVERED_MANIFEST_ROWS", {})
    nomic_row = {**FEED_ROW, "id": "nomic-embed-text", "name": "Nomic Embed Text", "context_window": 8192}
    monkeypatch.setattr(tinfoil, "fetch_json", lambda _: {"data": [nomic_row, FEED_ROW]})
    prices = tinfoil.fetch().prices
    assert MODEL in prices and nomic not in prices


def _payload(response: Any) -> dict[str, Any]:
    body = response.json()
    return body["data"] if "data" in body else body


@pytest.mark.asyncio
@pytest.mark.usefixtures("served")
@pytest.mark.parametrize("floor", ["confidential", "trusted"])
async def test_gateway_authorizes_a_confidential_embedding(floor: str) -> None:
    response = await _authorize({
        "model": MODEL, "route_type": "embeddings",
        "estimated_input_tokens": 12, "max_output_tokens": 1,
        "provider": {"min_privacy": floor}, "region": "us-central1",
    })
    assert response.status_code == 200, response.text
    payload = _payload(response)
    assert (payload["provider"], payload["model"], payload["upstream_model"]) == ("tinfoil", MODEL, NATIVE)
    assert all(c["provider"] == "tinfoil" for c in payload.get("route_candidates", []))


@pytest.mark.parametrize(("gateway_region", "available"), [
    ("us-central1", True), ("us-east4", True), ("europe-west4", True), ("us-west1", True),
    ("aws-eu-west-3", False), ("aws-eu-west-1", False), ("azure-australiaeast", False),
    ("azure-uaenorth", False), ("eu-west-3", False), ("unknown", False), ("", False),
])
def test_only_gcp_gateways_run_the_release_that_admits_it(gateway_region: str, available: bool) -> None:
    # QCP #1092 is rolled out on the GCP fleet only; a control plane on any
    # cloud must not hand this route to an AWS, Azure or unnamed gateway.
    assert provider_model_available_from_gateway_region("tinfoil", MODEL, gateway_region) is available


@pytest.mark.asyncio
@pytest.mark.usefixtures("served")
@pytest.mark.parametrize(("region", "expected"), [
    ("us-central1", 200), ("europe-west4", 200), ("aws-eu-west-3", 400), ("azure-australiaeast", 400),
    ("unknown", 400), (None, 400),
])
async def test_authorize_follows_the_requesting_gateway(region: str | None, expected: int) -> None:
    body: dict[str, Any] = {
        "model": MODEL, "route_type": "embeddings", "estimated_input_tokens": 12, "max_output_tokens": 1,
        "provider": {"only": ["tinfoil"], "min_privacy": "confidential", "allow_fallbacks": False},
    }
    if region is not None:
        body["region"] = region
    response = await _authorize(body)
    assert response.status_code == expected, response.text
    if expected != 200:
        _assert_no_financial_side_effects()
