"""Phala direct routes: listed and pinned to Phala, GCP first, never Confidential."""

from __future__ import annotations

from dataclasses import replace

from scripts.pricing.providers import phala
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    ModelEndpoint,
)
from trusted_router.catalog_privacy import endpoint_privacy_tier
from trusted_router.gateway_confidential_routes import _GATEWAY_ROUTES, gateway_supports_floor
from trusted_router.provider_contracts import PHALA_DIRECT_ROUTES
from trusted_router.routing_snapshot import _gateway_regions

GCP = ("europe-west4", "us-central1", "us-east4", "us-west1")
PRICE = {"prompt": "0.0000002", "completion": "0.0000008"}


def test_phala_direct_routes_are_never_confidential() -> None:
    assert len(PHALA_DIRECT_ROUTES) == 16
    # The gateway verifies only the managed embedding. No chat row was added.
    assert {route for route in _GATEWAY_ROUTES if route[0] == "phala"} == {
        ("phala", "qwen/qwen3-embedding-8b-phala", "qwen/qwen3-embedding-8b"),
    }
    for model_id, upstream_id in PHALA_DIRECT_ROUTES.items():
        prepaid = ModelEndpoint(
            id=f"{model_id}@phala/prepaid", model_id=model_id,
            provider="phala", usage_type="Credits", upstream_id=upstream_id,
        )
        # Unchanged by this table: the Phala namespace keeps the provider's
        # zero-retention policy, an upstream-author ID stays Standard.
        expected = PRIVACY_TIER_ZERO_RETENTION if upstream_id.startswith("phala/") else PRIVACY_TIER_STANDARD
        for endpoint in (prepaid, replace(prepaid, id=f"{model_id}@phala/byok", usage_type="BYOK")):
            assert endpoint_privacy_tier(endpoint) == expected
            assert not gateway_supports_floor(endpoint, {PRIVACY_TIER_CONFIDENTIAL})
            assert not gateway_supports_floor(endpoint, {PRIVACY_TIER_TRUSTED})
            regions = _gateway_regions(endpoint)
            if model_id == "phala/qwen4-35b-a3b-uncensored":
                # Older gateways serve it; only the prepaid key is GCP-only (#3617).
                assert regions.only == (GCP if endpoint.usage_type == "Credits" else None)
            else:
                assert regions.only == GCP and regions.requires_explicit_origin


def test_discovery_lists_a_direct_route_under_its_exact_id() -> None:
    rows, mapping = phala._discoverable_rows([
        *({"id": native, "pricing": PRICE} for native in PHALA_DIRECT_ROUTES.values()),
        # Not in PHALA_DIRECT_ROUTES, or unpriced.
        {"id": "qwen/qwen3.8-27b-next", "pricing": PRICE},
        {"id": "phala/qwen3.8-32b-uncensored", "pricing": PRICE},
        {"id": "xiaomi/xiaomi-ocr-1"},
    ])
    assert mapping == {native: model for model, native in PHALA_DIRECT_ROUTES.items()}
    assert sorted(row["id"] for row in rows) == sorted(PHALA_DIRECT_ROUTES.values())


def test_direct_routes_do_not_shadow_or_get_shadowed_by_existing_maps() -> None:
    # Where an older map already names a direct-route ID, both must agree.
    for model, native in PHALA_DIRECT_ROUTES.items():
        for older in (phala._NATIVE_TO_OR_ID, phala._STANDARD_PASSTHROUGH_TO_OR_ID):
            assert older.get(native, model) == model, native
