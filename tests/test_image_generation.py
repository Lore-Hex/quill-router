from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from tests.lifecycle_clock import catalog_predates
from trusted_router.catalog import endpoints_for_model
from trusted_router.catalog_data import Model
from trusted_router.catalog_registry import MODELS
from trusted_router.image_generation import (
    FIXED_IMAGE_PRICES_MICRODOLLARS,
    IMAGE_MODEL_ID_SET,
    OPENAI_IMAGE_MODEL_IDS,
    image_input_modalities,
)
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.provider_contracts import ATLAS_IMAGES, FAL_JPEG_IMAGES
from trusted_router.provider_lifecycle import DECART_LUCY_IMAGE_2_RETIREMENT_AT
from trusted_router.storage import STORE

# Image routes the tests below ride, priced as their hosts publish them today.
# Fixed-price models bill per image from FIXED_IMAGE_PRICES_MICRODOLLARS.
_IMAGE_ROUTES: dict[str, tuple[str, dict[str, Any]]] = {
    **{model: ("atlas-cloud", {"upstream_id": native}) for model, native in ATLAS_IMAGES.items()},
    "x-ai/grok-imagine-image-2.0": ("grok", {"upstream_id": "grok-imagine-image-2.0"}),
    "tencent/hy-image-v3.5-preview": ("tencent", {"upstream_id": "hy-image-v3.5-preview"}),
    "tencent/hy-image-v3.5": ("tencent", {"upstream_id": "hy-image-v3.5"}),
    "tencent/seedream-image-v5.0-flash": ("tencent", {"upstream_id": "seedream-image-v5.0-flash"}),
    "tencent/seedream-image-v5.5": ("tencent", {"upstream_id": "seedream-image-v5.5"}),
    "qwen/qwen-image-3": ("alibaba", {"upstream_id": "qwen-image-3.0"}),
    "qwen/qwen-image-3-pro": ("alibaba", {"upstream_id": "qwen-image-3.0-pro"}),
    "qwen/qwen-image-2.1-pro": ("alibaba", {"upstream_id": "qwen-image-2.1-pro"}),
    "google/gemini-3.1-flash-image": (
        "google-ai-studio",
        {
            "upstream_id": "gemini-3.1-flash-image",
            "prompt_price_microdollars_per_million_tokens": 527_500,
            "completion_price_microdollars_per_million_tokens": 63_300_000,
        },
    ),
    "recraft/recraftv4_1": ("recraft", {"upstream_id": "recraftv4_1"}),
    "recraft/recraftv4_1_pro": ("recraft", {"upstream_id": "recraftv4_1_pro"}),
    **(
        {"decart/lucy-image-2": ("decart", {"upstream_id": "lucy-image-2"})}
        if catalog_predates(DECART_LUCY_IMAGE_2_RETIREMENT_AT)
        else {}
    ),
    "black-forest-labs/flux-2-klein-4b": ("bfl", {"upstream_id": "flux-2-klein-4b"}),
    "black-forest-labs/flux-3-image-klein": ("bfl", {"upstream_id": "flux-3-image-klein"}),
    "black-forest-labs/flux-3-image": ("bfl", {"upstream_id": "flux-3-image"}),
    "black-forest-labs/flux-3-1-image": ("bfl", {"upstream_id": "flux-3.1-image"}),
    "krea/krea-2-medium": ("krea", {"upstream_id": "krea/krea-2/medium"}),
}


def _serve_image_models_on_fixture_routes(
    monkeypatch: pytest.MonkeyPatch, *model_ids: str
) -> None:
    """Which hosts list an image model today is provider state; what the
    catalog says about one comes from image_generation.py."""
    for model_id in model_ids:
        host, route = _IMAGE_ROUTES[model_id]
        fields = {
            "prompt_price_microdollars_per_million_tokens": 0,
            "completion_price_microdollars_per_million_tokens": 0,
            **route,
        }
        serve_on_fixture_route(
            monkeypatch, model_id, host, author=host,
            model=Model(
                id=model_id, name=model_id, provider=host, context_length=32_768,
                supports_chat=False,
                input_modalities=tuple(image_input_modalities(model_id)),
                output_modalities=("image",),
            ),
            **fields,
        )


def test_image_catalog_is_machine_readable_and_matches_general_filter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_image_models_on_fixture_routes(monkeypatch, *_IMAGE_ROUTES)
    response = client.get("/v1/images/models")
    assert response.status_code == 200, response.text
    models = response.json()["data"]
    public_image_ids = {model["id"] for model in models}
    assert public_image_ids == {
        model_id for model_id in IMAGE_MODEL_ID_SET if endpoints_for_model(model_id)
    }
    for model in models:
        assert model["architecture"]["output_modalities"] == ["image"]
        n = 4 if model["id"] in ATLAS_IMAGES else 1
        assert model["supported_parameters"]["n"] == {
            "type": "range",
            "min": n,
            "max": n,
            "default": n,
        }
        from trusted_router import tencent_media
        assert ("output_format" in model["supported_parameters"]) == (
            model["id"] in OPENAI_IMAGE_MODEL_IDS or model["id"] in ATLAS_IMAGES
            or model["id"] in FAL_JPEG_IMAGES or model["id"] in tencent_media.IMAGE
        )
        if model["id"] in tencent_media.IMAGE:
            fmt = "jpeg" if model["id"] == "tencent/wand-vega-image-2.0-flash" else "png"
            assert model["supported_parameters"]["output_format"]["values"] == [fmt]
        if model["id"] in FAL_JPEG_IMAGES:
            assert model["supported_parameters"]["output_format"] == {
                "type": "enum", "values": ["jpeg"], "default": "jpeg",
            }
            assert model["supported_parameters"]["size"]["values"] == ["1024x1024"]
        if model["id"] in ATLAS_IMAGES:
            assert model["pricing"]["request"] == "0.090429"
            assert "image" not in model["pricing"]
            assert model["supported_parameters"]["output_format"]["values"] == ["png"]
            endpoints = client.get(model["endpoints"]).json()["endpoints"]
            assert [ep["provider_slug"] for ep in endpoints] == ["atlas-cloud"]
            assert endpoints[0]["pricing"] == [
                {"billable": "output_image", "unit": "request", "variant": "1k", "cost_usd": 0.090429}
            ]
        assert "seed" not in model["supported_parameters"]
        assert model["supports_streaming"] is False
        assert model["endpoints"] == f"/v1/images/models/{model['id']}/endpoints"

    by_id = {model["id"]: model for model in models}
    gemini = by_id["google/gemini-3.1-flash-image"]
    assert gemini["supported_parameters"]["resolution"]["values"] == [
        "512",
        "1K",
        "2K",
        "4K",
    ]
    assert gemini["supported_parameters"]["input_references"] == {
        "type": "range",
        "min": 0,
        "max": 14,
    }
    assert by_id["recraft/recraftv4_1"]["architecture"]["input_modalities"] == ["text"]
    assert by_id["recraft/recraftv4_1"]["supported_parameters"]["resolution"] == {
        "type": "enum",
        "values": ["1K"],
        "default": "1K",
    }
    assert by_id["recraft/recraftv4_1_pro"]["supported_parameters"]["resolution"] == {
        "type": "enum",
        "values": ["2K"],
        "default": "2K",
    }
    if catalog_predates(DECART_LUCY_IMAGE_2_RETIREMENT_AT):
        decart = by_id["decart/lucy-image-2"]
        assert decart["architecture"]["input_modalities"] == ["text", "image"]
        assert decart["supported_parameters"]["input_references"] == {
            "type": "range",
            "min": 1,
            "max": 2,
        }
        assert decart["supported_parameters"]["resolution"] == {
            "type": "enum",
            "values": ["480p", "720p"],
            "default": "720p",
        }
        assert decart["pricing"]["image"] == "0.01055"
        assert decart["pricing"]["image_max"] == "0.0211"
    else:
        assert "decart/lucy-image-2" not in by_id
    assert by_id["recraft/recraftv4_1"]["architecture"]["modality"] == "text->image"

    general = client.get("/v1/models")
    assert general.status_code == 200, general.text
    general_by_id = {model["id"]: model for model in general.json()["data"]}
    if catalog_predates(DECART_LUCY_IMAGE_2_RETIREMENT_AT):
        assert general_by_id["decart/lucy-image-2"]["pricing"]["image"] == "0.01055"
        assert general_by_id["decart/lucy-image-2"]["pricing"]["image_max"] == "0.0211"
    else:
        assert "decart/lucy-image-2" not in general_by_id
    assert general_by_id["black-forest-labs/flux-2-klein-4b"]["pricing"]["image"] == "0.01477"

    filtered = client.get("/v1/models", params={"output_modalities": "image"})
    assert filtered.status_code == 200, filtered.text
    assert {model["id"] for model in filtered.json()["data"]} == public_image_ids
    assert MODELS["google/gemini-3.1-flash-image"].supports_chat is False


def test_image_filters_exclude_models_without_active_routes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.routes import catalog as catalog_routes

    monkeypatch.setattr(catalog_routes, "endpoints_for_model", lambda _model_id: [])
    dedicated = client.get("/v1/images/models")
    filtered = client.get("/v1/models", params={"output_modalities": "image"})
    assert dedicated.status_code == filtered.status_code == 200
    assert dedicated.json()["data"] == filtered.json()["data"] == []


def test_image_endpoint_catalog_reports_resolution_prices(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_image_models_on_fixture_routes(
        monkeypatch, "google/gemini-3.1-flash-image", "black-forest-labs/flux-2-klein-4b"
    )
    response = client.get("/v1/images/models/google/gemini-3.1-flash-image/endpoints")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["id"] == "google/gemini-3.1-flash-image"
    assert payload["endpoints"]
    endpoint = payload["endpoints"][0]
    assert endpoint["provider_slug"] == "google-ai-studio"
    assert endpoint["provider_tag"] == "google-ai-studio"
    assert endpoint["allowed_passthrough_parameters"] == []
    assert endpoint["supports_streaming"] is False
    input_prices = {
        row["billable"]: row["cost_usd"] for row in endpoint["pricing"] if row["unit"] == "token"
    }
    assert input_prices == {
        "input_text": 5.275e-07,
        "input_image": 5.275e-07,
    }
    prices = {
        row["variant"]: row["cost_usd"]
        for row in endpoint["pricing"]
        if row["billable"] == "output_image"
    }
    assert prices == {
        "512": 0.0472851,
        "1k": 0.070896,
        "2k": 0.106344,
        "4k": 0.159516,
    }

    missing = client.get("/v1/images/models/openai/gpt-5.4/endpoints")
    assert missing.status_code == 200
    assert missing.json() == {"id": "openai/gpt-5.4", "endpoints": []}

    fixed = client.get("/v1/images/models/black-forest-labs/flux-2-klein-4b/endpoints")
    assert fixed.status_code == 200, fixed.text
    fixed_endpoint = fixed.json()["endpoints"][0]
    assert fixed_endpoint["provider_slug"] == "bfl"
    assert fixed_endpoint["pricing"] == [
        {
            "billable": "output_image",
            "unit": "image",
            "variant": "1k",
            "cost_usd": 0.01477,
        }
    ]


@pytest.mark.parametrize("mid,rate", [
    ("google/gemini-3-pro-image", 126_600_000),
    ("google/gemini-3.1-flash-lite-image", 31_650_000),
])
def test_square_image_budget_is_enforced_before_a_hold(client, user_headers, mid, rate):
    key = client.post("/v1/keys", headers=user_headers, json={"name": "square"}).json()["data"]["hash"]
    for tokens in (1119, 1121, 16384, 1120):
        response = client.post("/v1/internal/gateway/authorize", json={
            "model": mid, "route_type": "images", "region": "us-central1", "api_key_hash": key,
            "estimated_input_tokens": 0, "max_output_tokens": tokens,
            "idempotency_key": f"square-{tokens}", "request_fingerprint": "a" * 64,
            "provider": {"only": ["google-ai-studio"], "allow_fallbacks": False},
        })
        if tokens != 1120:
            assert response.status_code == 400
            assert "1120" in response.text
        else:
            assert response.status_code == 200, response.text
            assert response.json()["data"]["estimated_cost_microdollars"] == 1120 * rate // 1_000_000


def test_gateway_authorizes_and_settles_only_image_models(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_image_models_on_fixture_routes(monkeypatch, "google/gemini-3.1-flash-image")
    created = client.post("/v1/keys", headers=user_headers, json={"name": "images"}).json()
    key_hash = created["data"]["hash"]

    rejected = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "openai/gpt-5.4-nano",
            "estimated_input_tokens": 16,
            "max_output_tokens": 1120,
            "route_type": "images",
            "idempotency_key": "image-text-model",
        },
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"]["type"] == "model_not_supported"

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "google/gemini-3.1-flash-image",
            "estimated_input_tokens": 16,
            "max_output_tokens": 1120,
            "route_type": "images",
            "idempotency_key": "image-one",
            "request_fingerprint": "a" * 64,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    assert auth["model"] == "google/gemini-3.1-flash-image"
    assert auth["estimated_cost_microdollars"] > 0
    assert {candidate["model"] for candidate in auth["route_candidates"]} <= IMAGE_MODEL_ID_SET

    settle = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth["authorization_id"],
            "actual_input_tokens": 16,
            "actual_output_tokens": 1120,
            "request_id": "img-request-one",
            "finish_reason": "stop",
            "route_type": "images",
            "selected_model": auth["model"],
            "selected_endpoint": auth["endpoint_id"],
            "elapsed_seconds": 1.5,
        },
    )
    assert settle.status_code == 200, settle.text
    result = settle.json()["data"]
    assert result["output_tokens"] == 1120
    assert result["cost_microdollars"] > 0
    generation = STORE.get_generation(result["generation_id"])
    assert generation is not None
    assert generation.route_type == "images"
    assert generation.tokens_completion == 1120


@pytest.mark.parametrize("model_id,provider,quote", [
    *((mid, "atlas-cloud", 90_429) for mid in ATLAS_IMAGES),
    ("x-ai/grok-imagine-image-2.0", "grok", 42_200),
    ("x-ai/grok-imagine-image-2.0", "grok", 84_400),
    ("tencent/hy-image-v3.5-preview", "tencent", 25320),
    ("tencent/hy-image-v3.5", "tencent", 25320),
    ("tencent/seedream-image-v5.0-flash", "tencent", 18990),
    ("tencent/seedream-image-v5.5", "tencent", 21100),
    ("qwen/qwen-image-3", "alibaba", 26116),
    ("qwen/qwen-image-3-pro", "alibaba", 36271),
    ("qwen/qwen-image-2.1-pro", "alibaba", 37277),
    ("black-forest-labs/flux-2-klein-4b", "bfl", 14_770),
    ("black-forest-labs/flux-3-image-klein", "bfl", 9_495),
    ("black-forest-labs/flux-3-image", "bfl", 50_640),
    ("black-forest-labs/flux-3-1-image", "bfl", 31_650),
    ("krea/krea-2-medium", "krea", 31_650),
])
def test_fixed_price_image_hold_settles_exactly_once(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
    provider: str,
    quote: int,
) -> None:
    _serve_image_models_on_fixture_routes(monkeypatch, model_id)
    published_quotes = {
        variant: customer_fixed_price_microdollars(cost)
        for variant, cost in FIXED_IMAGE_PRICES_MICRODOLLARS[model_id].items()
    }
    if model_id != "x-ai/grok-imagine-image-2.0":
        assert list(published_quotes) == ["1k"]
        billed = published_quotes["1k"]
    else:
        assert quote in published_quotes.values()
        billed = quote

    endpoints_resp = client.get(f"/v1/images/models/{model_id}/endpoints")
    assert endpoints_resp.status_code == 200, endpoints_resp.text
    endpoint_prices = next(
        ep["pricing"] for ep in endpoints_resp.json()["endpoints"] if ep["provider_slug"] == provider
    )
    assert any(
        row["billable"] == "output_image" and row["cost_usd"] == billed / 1_000_000
        for row in endpoint_prices
    )

    created = client.post("/v1/keys", headers=user_headers, json={"name": "fixed-images"}).json()
    key_hash = created["data"]["hash"]

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": model_id,
            "estimated_input_tokens": 1,
            "max_output_tokens": 1,
            "route_type": "images",
            "idempotency_key": "fixed-image-one",
            "region": "us-central1",
            "request_fingerprint": "b" * 64,
            "additional_cost_reservation_microdollars": billed,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    assert auth["provider"] == provider
    assert auth["additional_cost_reservation_microdollars"] == quote
    assert auth["estimated_cost_microdollars"] == quote
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert authorization.additional_cost_reservation_microdollars == quote
    assert authorization.estimated_microdollars == quote

    settle_body = {
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": 0,
        "actual_output_tokens": 0,
        "additional_cost_microdollars": billed,
        "request_id": "fixed-image-request-one",
        "finish_reason": "stop",
        "route_type": "images",
        "selected_model": auth["model"],
        "selected_endpoint": auth["endpoint_id"],
        "elapsed_seconds": 1.5,
    }
    settled = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert settled.status_code == 200, settled.text
    settled_data = settled.json()["data"]
    assert settled_data["cost_microdollars"] == quote
    generation = STORE.get_generation(settled_data["generation_id"])
    assert generation is not None
    assert generation.total_cost_microdollars == quote

    replay = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["cost_microdollars"] == quote
