"""Holds placed on November 30, 2026 from production route-health alerts.

Every Muna route is refused with HTTP 429, a provider-wide failure route
health never holds one route at a time, so Muna's prepaid routes are held. See
provider_contracts for the evidence and how to lift it.

The three Privatemode routes held the same day were lifted once every serving
cloud ran the re-pinned v1.65 attestation manifest: their failures were the
enclave refusing Privatemode's changed deployment, fail-closed.
"""

from __future__ import annotations

import pytest

from tests.provider_holds import committed_row, row_on_unserved_route_hold
from trusted_router import catalog_ingest
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.provider_contracts import (
    OPERATOR_HELD_PROVIDER_MODELS,
    PREPAID_PROVIDER_HOLD_REASONS,
    provider_route_reviewed_hold,
)

PRIVATEMODE_LIFTED = ("deepseek/deepseek-ocr-2", "z-ai/glm-5.3", "openai/gpt-oss-120b")


def _endpoints(provider: str, models: tuple[str, ...]) -> dict[str, ModelEndpoint]:
    return {
        f"{model}@{provider}/{usage}": ModelEndpoint(
            id=f"{model}@{provider}/{usage}", model_id=model, provider=provider,
            usage_type=usage, upstream_id=model,
        )
        for model in models for usage in ("Credits", "BYOK")
    }


@pytest.fixture
def no_other_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the holds under test decide: no manifest state, allowlist or
    authoritative manifest is read."""
    monkeypatch.setattr(catalog_ingest, "_provider_manifest_dark_model_ids", lambda: {})
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_SERVED_MODEL_ALLOWLIST", {})
    monkeypatch.setattr(catalog_ingest, "_AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS", frozenset())


@pytest.mark.parametrize("model_id", PRIVATEMODE_LIFTED)
def test_privatemode_routes_are_no_longer_held(no_other_filters: None, model_id: str) -> None:
    assert ("privatemode", model_id) not in OPERATOR_HELD_PROVIDER_MODELS
    assert not provider_route_reviewed_hold("privatemode", model_id, None)
    endpoints = _endpoints("privatemode", (model_id, "z-ai/glm-5.3-flash"))

    assert catalog_ingest._filter_unserved_provider_endpoints(endpoints) == endpoints


def test_muna_prepaid_routes_leave_the_catalog_and_byok_stays(no_other_filters: None) -> None:
    assert PREPAID_PROVIDER_HOLD_REASONS.get("muna") == "provider-access-unavailable"
    models = ("vendor/a", "vendor/b")
    endpoints = {**_endpoints("muna", models), **_endpoints("other-host", models)}

    filtered = catalog_ingest._filter_unserved_provider_endpoints(endpoints)

    assert filtered == {
        key: row for key, row in endpoints.items()
        if not (row.provider == "muna" and row.usage_type == "Credits")
    }


def test_lifted_privatemode_routes_are_built_and_probed() -> None:
    """Only a later, timestamped route-health hold may take a lifted route out."""
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.synthetic.probes import rotation_candidates

    built = {
        row.model_id for row in MODEL_ENDPOINTS.values()
        if row.provider == "privatemode" and row.usage_type == "Credits"
    }
    probed = set(rotation_candidates().get("privatemode", ()))
    for model_id in PRIVATEMODE_LIFTED:
        manifest = committed_row("privatemode", model_id)
        assert manifest is not None, model_id
        # The November operator hold stays lifted. The hourly refresh must
        # still be able to stop traffic to an independently failing route.
        live = not row_on_unserved_route_hold(manifest)
        assert (model_id in built) == live, model_id
        assert (model_id in probed) == live, model_id


@pytest.mark.live_catalog
def test_no_held_route_is_served_or_probed() -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.synthetic.probes import rotation_candidates

    assert not [
        row for row in MODEL_ENDPOINTS.values()
        if row.provider == "muna" and row.usage_type == "Credits"
    ]
    assert "muna" not in rotation_candidates()
    # A Muna request authorized before the hold still settles at the price it
    # was quoted: the route is archived for settlement, not for admission.
    from trusted_router.catalog import endpoint_for_id
    from trusted_router.catalog_registry import HELD_PREPAID_SETTLEMENT_ENDPOINTS
    from trusted_router.routes.internal.gateway import _endpoint_for_id_compat

    archived = [row for row in HELD_PREPAID_SETTLEMENT_ENDPOINTS.values() if row.provider == "muna"]
    assert archived
    for row in archived:
        assert endpoint_for_id(row.id) is None
        assert _endpoint_for_id_compat(row.id) == row
