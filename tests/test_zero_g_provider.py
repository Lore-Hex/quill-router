from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.pricing import base as pricing_base
from scripts.pricing import openai_catalog
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers import zero_g
from scripts.pricing.refresh import (
    _PRICING_RESULT_PROVIDER_ALIASES,
    PROVIDER_SLUGS,
)
from tests import catalog_vehicles
from trusted_router import catalog_ingest, refreshed_data
from trusted_router.catalog import PROVIDERS
from trusted_router.catalog_data import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    PRIVACY_TIER_CONFIDENTIAL,
    Model,
)
from trusted_router.catalog_privacy import (
    endpoint_e2ee,
    endpoint_privacy_tier,
    provider_privacy_tier,
)
from trusted_router.providers import OPENAI_COMPATIBLE_PROVIDERS, ProviderClient
from trusted_router.services.inference_errors import default_provider_secret_ref


def _marketplace() -> dict[str, Any]:
    """0G's two lists, each at the address that serves it."""
    models = [
        {
            "id": "0gm-1.0-35b-a3b",
            "name": "0GM 1.0 35B A3B",
            "context_length": 262_144,
            "max_completion_tokens": 32_768,
        },
        {
            "id": "0gm-1.0-35b-a3b-sia",
            "name": "0GM 1.0 35B A3B SIA",
            "context_length": 32_768,
            "max_completion_tokens": 16_384,
        },
        {
            "id": "glm-5.2",
            "name": "GLM 5.2 in the list of models",
            "context_length": 1_048_576,
            "max_completion_tokens": 131_072,
        },
    ]

    def route(
        model_id: str,
        *,
        prompt: str,
        completion: str,
        cached: str | None = None,
        trust_mode: str = "private",
        verifiability: str = "TeeML",
        model_type: str = "chatbot",
        healthy: bool = True,
    ) -> dict[str, Any]:
        return {
            "model_id": model_id,
            "canonical_id": model_id,
            "name": model_id,
            "service_type": model_type,
            "type": model_type,
            "trust_mode": trust_mode,
            "verifiability": verifiability,
            "tee_attested": verifiability == "TeeML",
            "is_healthy": healthy,
            "tee_type": "TDX",
            "tee_verifier": "0g",
            "context_length": 1_048_576,
            "max_completion_tokens": 131_072,
            "architecture": {
                "input_modalities": ["text"],
                "output_modalities": ["text"],
            },
            "supported_parameters": ["tools", "response_format", "thinking"],
            "pricing_usd": {
                "prompt": prompt,
                "completion": completion,
                "cached_prompt": cached,
            },
        }

    providers = [
        route(
            "0gm-1.0-35b-a3b",
            prompt="0.00000008",
            completion="0.00000048",
            cached="0.0000000266667",
        ),
        route(
            "0gm-1.0-35b-a3b-sia",
            prompt="0.00000008",
            completion="0.00000048",
            cached="0.0000000266667",
        ),
        route(
            "glm-5.2",
            prompt="0.0000009",
            completion="0.000003",
            cached="0.00000018",
        ),
        # A second private provider can be selected by 0G's router. The
        # highest active private price must win so settlement cannot underbill.
        route(
            "glm-5.2",
            prompt="0.000001",
            completion="0.0000032",
            cached="0.0000002",
        ),
        # TeeTLS attests only the routing proxy. It must never enter the
        # confidential provider manifest, even if it is cheaper.
        route(
            "glm-5.2",
            prompt="0.0000001",
            completion="0.0000002",
            trust_mode="verified",
            verifiability="TeeTLS",
        ),
        route(
            "claude-opus-4-8",
            prompt="0.000005",
            completion="0.000025",
            trust_mode="standard",
            verifiability="None",
        ),
        route(
            "z-image",
            prompt="0.01",
            completion="0.01",
            model_type="image",
        ),
        route(
            "dead-private-model",
            prompt="0.01",
            completion="0.01",
            healthy=False,
        ),
    ]
    return {
        "https://router-api.0g.ai/v1/models": {"object": "list", "data": models},
        "https://router-api.0g.ai/v1/providers": {"object": "list", "data": providers},
    }


def _catalog() -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
    models, providers = (reply["data"] for reply in _marketplace().values())
    return zero_g.parse_private_catalog(models, providers)


def _serve(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any], next_page_of: str = "") -> list[str]:
    """0G's API with these answers, whatever page is asked; the addresses that were asked."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        url = asked[-1].partition("?")[0]
        link = {"link": f'<{url}?page=2>; rel="next"'} if url == next_page_of else {}
        return httpx.Response(200, json=answers[url], headers=link)

    monkeypatch.setattr(
        pricing_base, "_provider_client",
        lambda **_kwargs: httpx.Client(transport=httpx.MockTransport(answer)),
    )
    return asked


def test_zero_g_parser_admits_only_healthy_private_teeml_chat_routes() -> None:
    prices, rows = _catalog()

    assert set(rows) == {
        "zero-g/0gm-1.0-35b-a3b",
        "zero-g/0gm-1.0-35b-a3b-sia",
        "z-ai/glm-5.2",
    }
    assert rows["z-ai/glm-5.2"]["private_provider_count"] == 2
    assert rows["z-ai/glm-5.2"]["trust_mode"] == "private"
    assert rows["z-ai/glm-5.2"]["verifiability"] == "TeeML"
    assert rows["z-ai/glm-5.2"]["tee_attested"] is True
    assert rows["z-ai/glm-5.2"]["supported_features"] == [
        "chat",
        "completion",
        "private_inference",
        "teeml",
        "tools",
        "json_mode",
        "structured_outputs",
        "reasoning",
        "prompt_caching",
    ]

    glm = prices["z-ai/glm-5.2"]
    assert glm.prompt_micro_per_m == 1_000_000
    assert glm.completion_micro_per_m == 3_200_000
    assert glm.tiers[0].prompt_cached_micro_per_m == 200_000
    assert prices["zero-g/0gm-1.0-35b-a3b"].prompt_micro_per_m == 80_000
    assert prices["zero-g/0gm-1.0-35b-a3b"].completion_micro_per_m == 480_000


def test_zero_g_future_private_model_families_normalize_without_allowlists() -> None:
    assert zero_g._canonical_model_id("claude-opus-5") == "anthropic/claude-opus-5"
    assert zero_g._canonical_model_id("gpt-5.6-sol") == "openai/gpt-5.6-sol"
    assert zero_g._canonical_model_id("kimi-k3") == "moonshotai/kimi-k3"
    assert zero_g._canonical_model_id("qwen3.7-plus") == "qwen/qwen3.7-plus"


def test_zero_g_fetch_forces_private_canary_and_enables_only_after_pong(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def probe(**kwargs: Any) -> bool:
        captured.update(kwargs)
        return True

    monkeypatch.setenv("ZERO_G_API_KEY", "test-key")
    asked = _serve(monkeypatch, _marketplace())
    monkeypatch.setattr(zero_g, "probe_openai_chat", probe)
    monkeypatch.setattr(zero_g, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(zero_g, "_LIVE_CANARY_OK", False)

    result = zero_g.fetch()

    assert result.slug == "zero-g"
    assert result.prices == _catalog()[0]
    assert sorted(asked) == sorted(_marketplace())
    assert result.fetched_url == "https://router-api.0g.ai/v1/providers"
    assert zero_g._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.2"]["display_name"] == "GLM 5.2 in the list of models"
    assert captured == {
        "base_url": "https://router-api.0g.ai/v1",
        "api_key": "test-key",
        "model": "0gm-1.0-35b-a3b",
        "extra_headers": {"X-0G-Provider-Trust-Mode": "private"},
        "expected_content": "PONG",
        "max_tokens": 256,
    }
    assert zero_g._LIVE_CANARY_OK is True
    assert all(
        row["routable"] is True
        for row in zero_g._DISCOVERED_MANIFEST_ROWS.values()
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"choices": [{"message": {"content": "PONG"}}]}, True),
        ({"choices": [{"message": {"content": "not pong"}}]}, False),
        ({"choices": []}, False),
        ({"unexpected": "shape"}, False),
    ],
)
def test_zero_g_canary_requires_exact_openai_pong(
    payload: dict[str, Any],
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class FakeResponse:
        status_code = 200

        @staticmethod
        def json() -> dict[str, Any]:
            return payload

    def post(url: str, **kwargs: Any) -> FakeResponse:
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    monkeypatch.setattr(openai_catalog.httpx, "post", post)

    assert (
        openai_catalog.probe_openai_chat(
            base_url=zero_g.BASE_URL,
            api_key="test-key",
            model="0gm-1.0-35b-a3b",
            extra_headers=zero_g.PRIVATE_TRUST_HEADERS,
            expected_content="PONG",
            max_tokens=256,
        )
        is expected
    )
    assert captured["url"] == "https://router-api.0g.ai/v1/chat/completions"
    assert captured["headers"]["X-0G-Provider-Trust-Mode"] == "private"
    assert captured["json"]["max_tokens"] == 256


@pytest.mark.parametrize("url", ["https://router-api.0g.ai/v1/models", "https://router-api.0g.ai/v1/providers"])
@pytest.mark.parametrize("reply", [[], {}, {"data": None}, {"data": {}}])
def test_zero_g_an_answer_without_its_list_changes_nothing(
    url: str, reply: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, {**_marketplace(), url: reply})
    monkeypatch.setattr(zero_g, "probe_openai_chat", lambda **_kwargs: pytest.fail("no list, no canary"))
    monkeypatch.setattr(zero_g, "_DISCOVERED_MANIFEST_ROWS", before := {"kept": {}})

    with pytest.raises(RuntimeError, match="has no data list"):
        zero_g.fetch()
    assert zero_g._DISCOVERED_MANIFEST_ROWS is before and before == {"kept": {}}


@pytest.mark.parametrize("url", ["https://router-api.0g.ai/v1/models", "https://router-api.0g.ai/v1/providers"])
@pytest.mark.parametrize(
    "mark",
    [
        {"has_more": True},
        {"next_cursor": "more"},
        {"pagination": {"page": 1, "total_pages": 3}},
        {"total": 250},
        {},  # Only its header names a next page.
    ],
    ids=lambda mark: next(iter(mark), "header"),
)
def test_zero_g_a_part_of_a_list_changes_nothing(
    url: str, mark: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model or a dearer provider that is only on the next page would be taken off sale or billed too low."""
    _serve(monkeypatch, {**_marketplace(), url: {**_marketplace()[url], **mark}}, "" if mark else url)
    monkeypatch.setattr(zero_g, "probe_openai_chat", lambda **_kwargs: pytest.fail("no list, no canary"))
    monkeypatch.setattr(zero_g, "_DISCOVERED_MANIFEST_ROWS", before := {"kept": {}})

    with pytest.raises(ValueError, match="catalog"):
        zero_g.fetch()
    assert zero_g._DISCOVERED_MANIFEST_ROWS is before and before == {"kept": {}}


def test_zero_g_missing_key_keeps_every_route_dark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ZERO_G_API_KEY", raising=False)
    _serve(monkeypatch, _marketplace())
    monkeypatch.setattr(zero_g, "probe_openai_chat", lambda **_kwargs: False)
    monkeypatch.setattr(zero_g, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(zero_g, "_LIVE_CANARY_OK", True)

    zero_g.fetch()

    assert zero_g._LIVE_CANARY_OK is False
    assert zero_g._DISCOVERED_MANIFEST_ROWS
    assert all(
        row["routable"] is False
        and row["routable_reason"] == "provider-canary-failed"
        for row in zero_g._DISCOVERED_MANIFEST_ROWS.values()
    )


def test_zero_g_manifest_writer_preserves_dark_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prices, rows = _catalog()
    manifest_path = tmp_path / "zero-g.json"
    manifest_path.write_text(
        json.dumps({"provider": "zero-g", "models": []}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(zero_g, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(zero_g, "_DISCOVERED_MANIFEST_ROWS", rows)
    monkeypatch.setattr(zero_g, "_LIVE_CANARY_OK", False)
    result = ProviderPricingResult(
        slug="zero-g",
        prices=prices,
        source="api",
        fetched_url=zero_g.URL,
    )

    zero_g.write_provider_manifest(result)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["model_count"] == 3
    assert manifest["source"] == manifest["pricing_source"] == "https://router-api.0g.ai/v1/providers"
    assert all(
        row["routable"] is False
        and row["routable_reason"] == "provider-canary-failed"
        for row in manifest["models"]
    )


def test_zero_g_catalog_and_local_adapter_request_private_tee_without_e2ee() -> None:
    provider = PROVIDERS["zero-g"]
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.provider_zero_data_retention is None
    assert provider.provider_confidential_compute is True
    assert provider.provider_e2ee is False
    assert provider_privacy_tier(provider) != PRIVACY_TIER_CONFIDENTIAL
    assert "TeeTLS" in provider.provider_policy
    assert "not in the trustedrouter/e2e pool" in provider.provider_policy
    assert "zero-g" in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert OPENAI_COMPATIBLE_PROVIDERS["zero-g"] == (
        ("ZERO_G_API_KEY",),
        "https://router-api.0g.ai/v1",
    )
    model = Model(
        id="z-ai/glm-5.2",
        name="GLM 5.2",
        provider="zero-g",
        context_length=1_048_576,
        upstream_id="glm-5.2",
    )
    assert ProviderClient._provider_extra_headers(model) == {
        "X-0G-Provider-Trust-Mode": "private"
    }
    assert default_provider_secret_ref("zero-g") == "env://ZERO_G_API_KEY"

    manifest_path = (
        refreshed_data.PROVIDER_MODELS / "zero-g.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    routable_rows = {
        row["id"]: row for row in manifest["models"] if row.get("routable") is True
    }
    zero_g_endpoints = {
        endpoint.model_id: endpoint
        for endpoint in catalog_vehicles.registry_endpoints().values()
        if endpoint.provider == "zero-g"
    }

    # Before the account canary passes the manifest is dark and imports no
    # routes. Once activated, the catalog must import exactly the canary-backed
    # private TeeML rows as prepaid-only endpoints.
    assert zero_g_endpoints.keys() == routable_rows.keys()
    assert all(
        row["trust_mode"] == "private"
        and row["verifiability"] == "TeeML"
        and row["tee_attested"] is True
        for row in routable_rows.values()
    )
    assert all(
        endpoint.usage_type == "Credits"
        and endpoint.upstream_id == routable_rows[model_id]["upstream_id"]
        for model_id, endpoint in zero_g_endpoints.items()
    )
    assert all(
        endpoint_e2ee(endpoint) is False
        and endpoint_privacy_tier(endpoint) != PRIVACY_TIER_CONFIDENTIAL
        for endpoint in zero_g_endpoints.values()
    )


def test_zero_g_activated_manifest_imports_prepaid_route_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = {
        "provider": "zero-g",
        "price_scale": "microdollars_per_million",
        "models": [
            {
                "id": "zero-g/test-private-model",
                "upstream_id": "test-private-model",
                "display_name": "Test Private Model",
                "model_type": "chat",
                "endpoints": ["chat/completions"],
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "context_length": 131_072,
                "routable": True,
                "trust_mode": "private",
                "verifiability": "TeeML",
                "tee_attested": True,
                "input_token_price_per_m": 80_000,
                "output_token_price_per_m": 480_000,
            }
        ],
    }
    (tmp_path / "zero-g.json").write_text(
        json.dumps(manifest) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()

    assert set(models) == {"zero-g/test-private-model"}
    assert set(endpoints) == {"zero-g/test-private-model@zero-g/prepaid"}
    endpoint = endpoints["zero-g/test-private-model@zero-g/prepaid"]
    assert endpoint.provider == "zero-g"
    assert endpoint.usage_type == "Credits"
    assert endpoint.upstream_id == "test-private-model"


def test_zero_g_hourly_refresh_and_optional_secret_wiring_are_complete() -> None:
    assert "zero_g" in PROVIDER_SLUGS
    assert _PRICING_RESULT_PROVIDER_ALIASES["zero_g"] == ("zero-g",)

    root = Path(__file__).resolve().parents[1]
    secrets = (root / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    rollout = (root / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )
    assert (
        'ensure_secret_from_env_file "ZERO_G_API_KEY" '
        '"trustedrouter-zero-g-api-key"'
    ) in secrets
    assert (
        'grant_tr_deploy_secret_access "trustedrouter-zero-g-api-key"'
        in secrets
    )
    assert (
        'add_secret_env_if_exists "ZERO_G_API_KEY" '
        '"trustedrouter-zero-g-api-key"'
    ) in rollout
    assert "Pull optional 0G Private Computer key" in workflow
    assert "ZERO_G_API_KEY=${KEY}" in workflow


def test_zero_g_public_provider_page_is_published(
    client: Any,
) -> None:
    page = client.get("/providers/zero-g")
    assert page.status_code == 200
    assert "0G Private Computer" in page.text
    assert "TeeML" in page.text
    assert "TeeTLS" in page.text

    providers = {
        row["id"]: row for row in client.get("/v1/providers").json()["data"]
    }
    provider = providers["zero-g"]
    assert provider["supports_prepaid"] is True
    assert provider["supports_byok"] is False
    assert provider["provider_confidential_compute"] is True
    assert provider["provider_e2ee"] is False

    sitemap = client.get("/sitemap-providers.xml")
    assert sitemap.status_code == 200
    assert "https://trustedrouter.com/providers/zero-g" in sitemap.text
