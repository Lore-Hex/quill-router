from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.pricing.deepinfra_native import decision_row
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
from trusted_router.catalog_ingest import _apply_provider_manifest_expiry
from trusted_router.provider_contracts import (
    DREX_DECISIONS,
    provider_model_available_from_gateway_region,
)
from trusted_router.provider_manifest_policy import (
    EXPIRED_PROVIDER_MANIFEST,
    decision_manifest_price_is_valid,
    provider_manifest_row_pricing_deadlines,
)

OFFER: dict[str, Any] = {
    "model_name": "nace-ai/drex-max", "type": "decision", "max_tokens": 262144,
    "pricing": {"type": "tokens", "cents_per_input_token": 0.000012, "cents_per_output_token": 0,
                "short": "$0.12 / 1M tokens", "discount": 0.5, "rate_per_input_token_cached": 1},
}
SEEN = datetime(2026, 12, 9, 3, tzinfo=UTC)


@pytest.mark.parametrize("model", sorted(DREX_DECISIONS))
def test_typed_prepaid_only(model: str) -> None:
    v2 = model == "nace-ai/drex-max-v2"
    offer = {**OFFER, "model_name": model}
    if v2:
        offer["pricing"] = {**OFFER["pricing"], "discount": None, "short": "$0.06 / 1M tokens",
                            "cents_per_input_token": 0.000006}
        for bad in ({"discount": 0.5}, {"cents_per_input_token": 0.000012}, {"cents_per_output_token": 0.1}):
            assert decision_row(model, {**offer, "pricing": {**offer["pricing"], **bad}}, SEEN) is None
    row = decision_row(model, offer, SEEN)
    assert row and decision_manifest_price_is_valid(row)
    assert (row["input_token_price_per_m"], row["output_token_price_per_m"]) == (60_000 if v2 else 120_000, 0)
    assert not decision_manifest_price_is_valid({**row, "upstream_id": "other"})
    assert not decision_manifest_price_is_valid({**row, "pricing_valid_until": None})
    assert row["pricing_valid_until"] == "2026-12-10T00:00:00+00:00"


# DeepInfra deprecates both models on 2026-12-19 (provider_lifecycle), and the
# refresh stops renewing an offer once DeepInfra marks it deprecated, so the
# committed catalog may hold zero routes before the cutover. Whatever it holds
# must still be exactly the reviewed prepaid decision route.
@pytest.mark.parametrize("model", sorted(DREX_DECISIONS))
def test_any_route_is_the_reviewed_decision_route(model: str) -> None:
    routes = [e for e in MODEL_ENDPOINTS.values() if model in (e.model_id, e.upstream_id)]
    assert len(routes) <= 1
    assert (model in MODELS) == bool(routes)
    for e in routes:
        assert MODELS[model].supports_decide and not MODELS[model].supports_chat
        assert (e.model_id, e.provider, e.upstream_id, e.usage_type) == (model, "deepinfra", model, "Credits")
        expected = 63_300 if model == "nace-ai/drex-max-v2" else 126_600
        assert (e.prompt_price_microdollars_per_million_tokens, e.completion_price_microdollars_per_million_tokens) == (expected, 0)
        assert e.catalog_valid_until is not None
        assert e.catalog_is_current(at=e.catalog_valid_until - timedelta(seconds=1))
        assert not e.catalog_is_current(at=e.catalog_valid_until)
        assert provider_model_available_from_gateway_region("deepinfra", model, "us-central1")
        assert not provider_model_available_from_gateway_region("deepinfra", model, "eu-west-1")


@pytest.mark.parametrize("change", [
    {"discount": 0}, {"discount_ends_at": "2026-12-09T04:00:00Z"}, {"cents_per_output_token": None},
    {"cents_per_output_token": 0.1}, {"cents_per_input_token": 0.000024}, {"short": "$0.24 / 1M tokens"},
    {"type": "image"}, {"table": []}, {"rate_per_input_token_cached": 0.5},
])
def test_unreviewed_offer_cannot_renew(change: dict[str, Any]) -> None:
    assert decision_row(OFFER["model_name"], {**OFFER, "pricing": {**OFFER["pricing"], **change}}, SEEN) is None


# The 2026-12 deprecation arrived as `deprecated` on DeepInfra's public list;
# a deprecated, redirected, private or reshaped offer must never renew.
@pytest.mark.parametrize("change", [
    {"deprecated": 1797661632}, {"replaced_by": "nace-ai/drex-max-v2"}, {"private": 1},
    {"type": "text-generation"}, {"max_tokens": 131072}, {"model_name": "nace-ai/drex-max-v2"},
])
def test_unreviewed_model_cannot_renew(change: dict[str, Any]) -> None:
    assert decision_row(OFFER["model_name"], {**OFFER, **change}, SEEN) is None


def test_expiry_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    model = OFFER["model_name"]
    rows = [{"id": model}, {"id": "unrelated", "pricing_valid_until": "bad"}]
    assert provider_manifest_row_pricing_deadlines("deepinfra", {"models": rows}) == {model: EXPIRED_PROVIDER_MANIFEST}
    monkeypatch.setattr("trusted_router.catalog_ingest.provider_manifest_model_deadlines", lambda: {})
    routes = {k: e for k, e in MODEL_ENDPOINTS.items() if e.provider == "deepinfra"}
    assert len(routes) > 2
    for k, e in _apply_provider_manifest_expiry(routes).items():
        if e.model_id in DREX_DECISIONS or e.model_id == "nvidia/nemotron-3.5-decision-8b":
            assert not e.catalog_is_current(at=SEEN)
        else:
            assert e == routes[k]
