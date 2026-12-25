from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.pricing.providers import gmi
from tests.pinned_manifests import (
    GMI_HY4_PREVIEW,
    GMI_KIMI_K3,
    PHALA_KIMI_K3,
    serve_manifest_rows,
)
from tests.provider_holds import assert_still_served
from trusted_router import refreshed_data
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, model_open_weights
from trusted_router.catalog_data import PRIVACY_TIER_STANDARD, ModelEndpoint
from trusted_router.catalog_privacy import (
    endpoint_confidential_compute,
    endpoint_e2ee,
    endpoint_privacy_tier,
    endpoint_stores_content,
    endpoint_zero_data_retention,
)
from trusted_router.pricing import (
    _provider_manifest_customer_price,
    _provider_manifest_price_cost,
    _provider_manifest_price_scale,
)
from trusted_router.provider_contracts import PREPAID_PROVIDER_HOLD_REASONS

KIMI_K3 = "moonshotai/kimi-k3"
HY4_PREVIEW = "tencent/hy4-preview"


def test_gmi_hourly_parser_discovers_kimi_k3_exact_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_payload = {
        "data": [
            {
                "id": KIMI_K3,
            }
        ]
    }
    price_payload = {
        "modelPrices": [
            {
                "billingType": "llm",
                "modelName": KIMI_K3,
                "pricePer1mPromptToken": 3_000_000,
                "pricePer1mCompletionToken": 15_000_000,
                "tiers": [
                    {
                        "threshold": 0,
                        "inputPrice": 3_000_000,
                        "outputPrice": 15_000_000,
                        "cacheReadPrice": 300_000,
                    }
                ],
            }
        ]
    }

    def fake_fetch_json(url: str, **_kwargs: object) -> object:
        return price_payload if url == gmi.PRICE_URL else catalog_payload

    monkeypatch.setenv("GMI_API_KEY", "test-gmi-key")
    monkeypatch.setattr(gmi, "fetch_json", fake_fetch_json)

    result = gmi.fetch()

    assert result.prices[KIMI_K3].prompt_micro_per_m == 3_000_000
    assert result.prices[KIMI_K3].completion_micro_per_m == 15_000_000
    assert result.prices[KIMI_K3].tiers[0].prompt_cached_micro_per_m == 300_000
    assert gmi.UPSTREAM_ID_MAP[KIMI_K3] == KIMI_K3


def test_gmi_parser_uses_origin_list_price_over_temporary_discount() -> None:
    price = gmi._price_from_billing_row(
        {
            "tiers": [
                {
                    "threshold": 0,
                    "inputPrice": 742_000,
                    "outputPrice": 2_332_000,
                    "cacheReadPrice": 137_800,
                    "originInputPrice": 1_400_000,
                    "originOutputPrice": 4_400_000,
                    "originCacheReadPrice": 260_000,
                }
            ]
        }
    )

    assert price is not None
    assert price.prompt_micro_per_m == 1_400_000
    assert price.completion_micro_per_m == 4_400_000
    assert price.tiers[0].prompt_cached_micro_per_m == 260_000


def test_gmi_parser_never_uses_origin_price_below_current_price() -> None:
    price = gmi._price_from_billing_row(
        {
            "tiers": [
                {
                    "threshold": 0,
                    "inputPrice": 2_000_000,
                    "outputPrice": 6_000_000,
                    "cacheReadPrice": 500_000,
                    "originInputPrice": 1_000_000,
                    "originOutputPrice": 3_000_000,
                    "originCacheReadPrice": 250_000,
                }
            ]
        }
    )

    assert price is not None
    assert price.prompt_micro_per_m == 2_000_000
    assert price.completion_micro_per_m == 6_000_000
    assert price.tiers[0].prompt_cached_micro_per_m == 500_000


def test_gmi_parser_protects_legacy_rows_without_tiers() -> None:
    price = gmi._price_from_billing_row(
        {
            "pricePer1mPromptToken": 400_000,
            "pricePer1mCompletionToken": 800_000,
            "originPricePer1mPromptToken": 1_000_000,
            "originPricePer1mCompletionToken": 2_000_000,
        }
    )

    assert price is not None
    assert price.prompt_micro_per_m == 1_000_000
    assert price.completion_micro_per_m == 2_000_000


def test_gmi_recovers_live_model_omitted_from_authenticated_catalog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "gmi.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "gmi",
                "models": [
                    {
                        "id": "z-ai/glm-5.2",
                        "upstream_id": "zai-org/GLM-5.2-FP8",
                        "display_name": "GMI Cloud GLM 5.2",
                        "model_type": "chat",
                        "context_length": 1_048_576,
                        "max_output_tokens": 131_072,
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                        "endpoints": ["chat/completions"],
                        "status": 1,
                        "input_token_price_per_m": 980_000,
                        "output_token_price_per_m": 3_080_000,
                        "cached_input_token_price_per_m": 182_000,
                        "missing_since": "2026-08-13",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    price_payload = {
        "modelPrices": [
            {
                "billingType": "llm",
                "modelName": "zai-org/GLM-5.2-FP8",
                "pricePer1mPromptToken": 742_000,
                "pricePer1mCompletionToken": 2_332_000,
                "tiers": [
                    {
                        "threshold": 0,
                        "inputPrice": 742_000,
                        "outputPrice": 2_332_000,
                        "cacheReadPrice": 137_800,
                    }
                ],
            }
        ]
    }
    canary_calls: list[dict[str, object]] = []

    def fake_fetch_json(url: str, **_kwargs: object) -> object:
        return price_payload if url == gmi.PRICE_URL else {"data": []}

    def fake_probe(**kwargs: object) -> bool:
        canary_calls.append(kwargs)
        return True

    monkeypatch.setenv("GMI_API_KEY", "test-gmi-key")
    monkeypatch.setattr(gmi, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(gmi, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(gmi, "probe_openai_chat", fake_probe)

    result = gmi.fetch()
    gmi.write_provider_manifest(result)

    assert result.prices["z-ai/glm-5.2"].prompt_micro_per_m == 742_000
    assert result.prices["z-ai/glm-5.2"].completion_micro_per_m == 2_332_000
    assert canary_calls == [
        {
            "base_url": gmi.BASE_URL,
            "api_key": "test-gmi-key",
            "model": "zai-org/GLM-5.2-FP8",
            "expected_content": "PONG",
            "max_tokens": 256,
        }
    ]
    written = json.loads(manifest_path.read_text(encoding="utf-8"))
    row = next(item for item in written["models"] if item["id"] == "z-ai/glm-5.2")
    assert row["input_token_price_per_m"] == 742_000
    assert row["output_token_price_per_m"] == 2_332_000
    assert row["cached_input_token_price_per_m"] == 137_800
    assert "missing_since" not in row


def test_gmi_does_not_recover_an_omitted_model_when_canary_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    price_payload = {
        "modelPrices": [
            {
                "billingType": "llm",
                "modelName": "zai-org/GLM-5.2-FP8",
                "pricePer1mPromptToken": 742_000,
                "pricePer1mCompletionToken": 2_332_000,
            }
        ]
    }

    def fake_fetch_json(url: str, **_kwargs: object) -> object:
        return price_payload if url == gmi.PRICE_URL else {"data": []}

    monkeypatch.setenv("GMI_API_KEY", "test-gmi-key")
    monkeypatch.setattr(gmi, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(gmi, "probe_openai_chat", lambda **_kwargs: False)

    result = gmi.fetch()

    assert "z-ai/glm-5.2" not in result.prices
    assert "z-ai/glm-5.2" not in gmi._DISCOVERED_MANIFEST_ROWS


def test_gmi_kimi_k3_is_a_verified_prepaid_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The route built from GMI's pinned manifest row: how the catalog prices a
    # verified GMI row holds whatever GMI lists today.
    serve_manifest_rows(monkeypatch, tmp_path, "gmi", [GMI_KIMI_K3])
    endpoint = MODEL_ENDPOINTS[f"{KIMI_K3}@gmi/prepaid"]

    assert endpoint.upstream_id == "moonshotai/kimi-k3"
    assert endpoint.prompt_price_microdollars_per_million_tokens == 3_165_000
    assert endpoint.completion_price_microdollars_per_million_tokens == 15_825_000


def test_gmi_glm54_verified_prepaid_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    mid = "z-ai/glm-5.4"
    native = "zai-org/GLM-5.4"
    assert mid in gmi._VERIFIED_PREPAID_MODELS
    assert gmi.UPSTREAM_ID_MAP[mid] == native
    serve_manifest_rows(monkeypatch, tmp_path, "gmi", [{
        "id": mid, "upstream_id": native, "display_name": "ZAI: GLM-5.4",
        "model_type": "chat", "endpoints": ["chat/completions"],
        "context_length": 1_048_576, "input_modalities": ["text"], "output_modalities": ["text"],
        "input_token_price_per_m": 1_400_000, "output_token_price_per_m": 4_400_000,
        "cached_input_token_price_per_m": 260_000, "status": 1,
    }])
    endpoint = MODEL_ENDPOINTS[f"{mid}@gmi/prepaid"]
    assert endpoint.upstream_id == native == MODEL_ENDPOINTS[f"{mid}@gmi/byok"].upstream_id
    assert endpoint.prompt_price_microdollars_per_million_tokens == 1_477_000
    assert endpoint.completion_price_microdollars_per_million_tokens == 4_642_000


def test_gmi_hy4_preview_is_a_verified_prepaid_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assert HY4_PREVIEW in gmi._VERIFIED_PREPAID_MODELS
    serve_manifest_rows(monkeypatch, tmp_path, "gmi", [GMI_HY4_PREVIEW])
    endpoint = MODEL_ENDPOINTS[f"{HY4_PREVIEW}@gmi/prepaid"]

    assert endpoint.upstream_id == HY4_PREVIEW
    assert endpoint.prompt_price_microdollars_per_million_tokens == 879_870
    assert endpoint.completion_price_microdollars_per_million_tokens == 2_638_555
    assert model_open_weights(MODELS[HY4_PREVIEW]) is True


@pytest.mark.provider_health
def test_gmi_serves_its_verified_kimi_k3_and_hy4_preview() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    assert_still_served(f"{KIMI_K3}@gmi/prepaid")
    assert_still_served(f"{HY4_PREVIEW}@gmi/prepaid")


@pytest.mark.live_catalog
def test_every_gmi_prepaid_route_is_billed_from_provider_list_price() -> None:
    manifest_path = (
        refreshed_data.PROVIDER_MODELS / "gmi.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    price_scale = _provider_manifest_price_scale(manifest)
    list_prices = {row["id"]: row for row in manifest["models"]}
    gmi_prepaid = {
        endpoint.model_id: endpoint
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "gmi" and endpoint.usage_type == "Credits"
    }

    assert set(gmi_prepaid) <= set(list_prices)
    for model_id, endpoint in gmi_prepaid.items():
        row = list_prices[model_id]
        prompt_cost = _provider_manifest_price_cost(
            row["input_token_price_per_m"], price_scale=price_scale
        )
        completion_cost = _provider_manifest_price_cost(
            row["output_token_price_per_m"], price_scale=price_scale
        )
        assert endpoint.prompt_price_microdollars_per_million_tokens == (
            _provider_manifest_customer_price(prompt_cost, apply_markup=True)
        )
        assert endpoint.completion_price_microdollars_per_million_tokens == (
            _provider_manifest_customer_price(completion_cost, apply_markup=True)
        )


def test_phala_kimi_k3_pass_through_is_standard_not_confidential() -> None:
    # Privacy classification is a rule of the exact upstream route, whatever
    # Phala lists today.
    endpoint = ModelEndpoint(
        id=f"{KIMI_K3}@phala/prepaid", model_id=KIMI_K3,
        provider="phala", usage_type="Credits", upstream_id="moonshotai/kimi-k3",
    )

    assert endpoint.upstream_id == "moonshotai/kimi-k3"
    assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD
    assert endpoint_stores_content(endpoint) is True
    assert endpoint_zero_data_retention(endpoint) is False
    assert endpoint_confidential_compute(endpoint) is False
    assert endpoint_e2ee(endpoint) is False


def test_phala_glm_52_pass_through_is_standard_not_confidential() -> None:
    endpoint = ModelEndpoint(
        id="z-ai/glm-5.2@phala/prepaid", model_id="z-ai/glm-5.2",
        provider="phala", usage_type="Credits", upstream_id="z-ai/glm-5.2",
    )

    assert endpoint.upstream_id == "z-ai/glm-5.2"
    assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD
    assert endpoint_stores_content(endpoint) is True
    assert endpoint_zero_data_retention(endpoint) is False
    assert endpoint_confidential_compute(endpoint) is False
    assert endpoint_e2ee(endpoint) is False


@pytest.mark.live_catalog
def test_phala_glm_53_pass_through_is_standard_not_confidential() -> None:
    # Privacy classification stays correct even while the dispatch route is held.
    assert "z-ai/glm-5.3-flash@phala/prepaid" not in MODEL_ENDPOINTS
    endpoint = ModelEndpoint(
        id="z-ai/glm-5.3-flash@phala/prepaid", model_id="z-ai/glm-5.3-flash",
        provider="phala", usage_type="Credits", upstream_id="z-ai/glm-5.3-flash",
    )

    assert endpoint.upstream_id == "z-ai/glm-5.3-flash"
    assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD
    assert endpoint_stores_content(endpoint) is True
    assert endpoint_zero_data_retention(endpoint) is False
    assert endpoint_confidential_compute(endpoint) is False
    assert endpoint_e2ee(endpoint) is False


def test_new_phala_glm_release_is_dynamically_standard_not_confidential() -> None:
    # GLM 5.3 is intentionally absent from the static privacy-override table.
    # The exact upstream route must carry the boundary for future releases.
    assert "z-ai/glm-5.3@phala/prepaid" not in MODEL_ENDPOINTS
    endpoint = ModelEndpoint(
        id="z-ai/glm-5.3@phala/prepaid", model_id="z-ai/glm-5.3",
        provider="phala", usage_type="Credits", upstream_id="z-ai/glm-5.3",
    )

    assert endpoint.upstream_id == "z-ai/glm-5.3"
    assert endpoint_privacy_tier(endpoint) == PRIVACY_TIER_STANDARD
    assert endpoint_stores_content(endpoint) is True
    assert endpoint_zero_data_retention(endpoint) is False
    assert endpoint_confidential_compute(endpoint) is False
    assert endpoint_e2ee(endpoint) is False


@pytest.mark.provider_health
def test_phala_serves_its_kimi_k3_and_glm_52_pass_through_routes() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    assert_still_served(f"{KIMI_K3}@phala/prepaid")
    assert_still_served("z-ai/glm-5.2@phala/prepaid")


def test_kimi_k3_public_catalog_reports_route_specific_phala_posture(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Exercise the privacy contract with a healthy managed key.
    monkeypatch.delitem(PREPAID_PROVIDER_HOLD_REASONS, "phala", raising=False)
    serve_manifest_rows(monkeypatch, tmp_path, "phala", [PHALA_KIMI_K3])
    response = client.get("/v1/models/moonshotai/kimi-k3/endpoints")

    assert response.status_code == 200
    phala = next(
        row
        for row in response.json()["data"]
        if row["provider"] == "phala" and row["usage_type"] == "Credits"
    )
    assert phala["upstream_id"] == "moonshotai/kimi-k3"
    assert phala["trustedrouter"]["privacy_tier"] == PRIVACY_TIER_STANDARD
    assert phala["trustedrouter"]["stores_content"] is True
    assert phala["trustedrouter"]["provider_zero_data_retention"] is False
    assert phala["trustedrouter"]["provider_confidential_compute"] is False
    assert phala["trustedrouter"]["provider_e2ee"] is False
    assert "pass-through" in phala["trustedrouter"]["provider_policy"].casefold()
