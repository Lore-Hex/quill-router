"""Phala's fixed-width ACI vectors must never mix with a shared Qwen index."""

from dataclasses import replace
from pathlib import Path

import pytest

from tests.pinned_manifests import serve_manifest_rows
from tests.test_decide_models import _assert_no_financial_side_effects, _authorize
from trusted_router import catalog
from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.request_capabilities import endpoint_capabilities
from trusted_router.token_auction.offerable import offerable_pairs

NATIVE = "qwen/qwen3-embedding-8b"
MODEL = NATIVE + "-phala"
PINNED = {
    "id": MODEL, "upstream_id": NATIVE, "display_name": "Qwen3 Embedding 8B (Phala)",
    "model_type": "embedding", "context_length": 32768, "provider_route_class": "aci_embedding",
    "status": 1, "input_modalities": ["text"], "output_modalities": ["embeddings"],
    "endpoints": ["embeddings"], "input_token_price_per_m": 10_000, "output_token_price_per_m": 0,
}


@pytest.fixture(autouse=True)
def serve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "phala", [PINNED])


def test_managed_only() -> None:
    model = catalog.MODELS[MODEL]
    assert model.supports_embeddings and not model.supports_chat and model.context_length == 32768
    endpoint, = catalog.endpoints_for_model(MODEL)
    assert endpoint.id == MODEL + "@phala/prepaid" and endpoint.upstream_id == NATIVE
    assert endpoint.prompt_price_microdollars_per_million_tokens == 10_550
    assert endpoint.completion_price_microdollars_per_million_tokens == 0
    assert not endpoint.supported_parameters
    assert endpoint_capabilities(model, endpoint)["confidential"]
    assert gateway_supports_floor(endpoint, {PRIVACY_TIER_CONFIDENTIAL})
    assert not gateway_supports_floor(endpoint, {PRIVACY_TIER_TRUSTED})
    assert all(e.provider != "phala" for e in catalog.endpoints_for_model(NATIVE))
    assert all(pair.model != MODEL for pair in offerable_pairs())
    for other in (
        replace(endpoint, usage_type="BYOK", id=MODEL + "@phala/byok"),
        replace(endpoint, model_id=NATIVE),
        replace(endpoint, upstream_id="phala/other"),
        replace(endpoint, input_modalities=("image", "text")),
        replace(endpoint, id="other"),
    ):
        assert not gateway_supports_floor(other, {PRIVACY_TIER_CONFIDENTIAL})
        assert not catalog.endpoint_meets_privacy_requirement(other, PRIVACY_TIER_CONFIDENTIAL)


@pytest.mark.asyncio
@pytest.mark.parametrize(("region", "floor", "expected"), [
    ("us-central1", "confidential", 200), ("us-east4", "confidential", 200),
    ("europe-west4", "confidential", 200), ("us-west1", "confidential", 200),
    ("aws-eu-west-1", "confidential", 400), ("azure-australiaeast", "confidential", 400),
    ("unknown", "confidential", 400), ("us-central1", "trusted", 400),
])
async def test_authorize_exact_identity(region: str, floor: str, expected: int) -> None:
    response = await _authorize({
        "model": MODEL, "route_type": "embeddings", "region": region,
        "estimated_input_tokens": 12, "max_output_tokens": 1,
        "provider": {"only": ["phala"], "min_privacy": floor, "allow_fallbacks": False},
    })
    assert response.status_code == expected
    if expected != 200:
        _assert_no_financial_side_effects()
        return
    body = response.json()
    data = body.get("data", body)
    assert (data["provider"], data["model"], data["upstream_model"]) == ("phala", MODEL, NATIVE)
    assert data["usage_type"] == "Credits"
    assert all(c["provider"] == "phala" for c in data.get("route_candidates", []))
