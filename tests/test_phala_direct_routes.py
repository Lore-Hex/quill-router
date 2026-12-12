"""Phala direct routes: Confidential on their exact route, GCP first."""

from __future__ import annotations

from dataclasses import replace

from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL, ModelEndpoint
from trusted_router.catalog_privacy import endpoint_privacy_tier
from trusted_router.gateway_confidential_routes import _GATEWAY_ROUTES, gateway_supports_floor
from trusted_router.provider_contracts import (
    EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL,
    PHALA_DIRECT_GATEWAY_REGIONS,
    PHALA_DIRECT_ROUTES,
)
from trusted_router.routing_snapshot import _gateway_regions


def test_phala_direct_routes_are_confidential_on_the_gcp_gateway() -> None:
    assert {(m, u) for (p, m, u) in _GATEWAY_ROUTES if p == "phala"} == set(PHALA_DIRECT_ROUTES.items())
    for model_id, upstream_id in PHALA_DIRECT_ROUTES.items():
        endpoint = ModelEndpoint(
            id=f"{model_id}@phala/prepaid", model_id=model_id,
            provider="phala", usage_type="Credits", upstream_id=upstream_id,
        )
        assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_CONFIDENTIAL
        assert gateway_supports_floor(endpoint, {PRIVACY_TIER_CONFIDENTIAL})
        assert EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL[("phala", model_id)] == PHALA_DIRECT_GATEWAY_REGIONS
        byok = replace(endpoint, id=f"{model_id}@phala/byok", usage_type="BYOK")
        assert endpoint_privacy_tier(byok) != PRIVACY_TIER_CONFIDENTIAL and _gateway_regions(byok).only == ()
