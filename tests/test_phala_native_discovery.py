"""Phala discovery must use its first-party catalog, never Redpill's."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts import check_price_coverage
from scripts.pricing.providers import phala
from tests.pinned_manifests import build_manifest_rows
from trusted_router.provider_contracts import (
    PREPAID_PROVIDER_HOLD_REASONS,
    provider_route_reviewed_hold,
)

CATALOG_URL = "https://inference.phala.com/v1/models"


def test_phala_qwen_derivative_keeps_its_exact_identity() -> None:
    native = "phala/qwen4-35b-a3b-uncensored"
    price = {"prompt": "0.00000006", "completion": "0.00000036"}
    rows, mapping = phala._discoverable_rows([
        {"id": native, "pricing": price},
        {"id": "phala/qwen4-35b-a3b-uncensored-latest", "pricing": price},
    ])
    assert mapping == {native: native}
    assert [row["id"] for row in rows] == [native]
    assert phala._discoverable_rows([{"id": native}]) == ([], {})


EMBEDDINGS_URL = "https://inference.phala.com/v1/embeddings/models"
EMBEDDING = {
    "id": "qwen/qwen3-embedding-8b", "is_tee": True, "providers": ["phala"],
    "input_modalities": ["text", "embeddings"], "output_modalities": ["embeddings"],
    "supported_endpoints": ["/v1/embeddings"], "context_length": 32768,
    "pricing": {"prompt": "0.00000001", "completion": "0"},
}
MODEL_ID = "z-ai/glm-5.3"
CATALOG = {
    "data": [
        {
            "id": MODEL_ID,
            "name": "Z.ai: GLM 5.3",
            "context_length": 1_048_576,
            "max_output_length": 131_072,
            "pricing": {
                "prompt": "0.0000014",
                "completion": "0.0000044",
                "input_cache_read": "0.00000026",
            },
        }
    ]
}


@pytest.fixture(autouse=True)
def isolate_discovery_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phala, "UPSTREAM_ID_MAP", dict(phala.UPSTREAM_ID_MAP))
    monkeypatch.setattr(phala, "_DISCOVERED_MANIFEST_ROWS", {})


def mock_catalog(
    monkeypatch: pytest.MonkeyPatch,
    *,
    payload: Any = CATALOG,
    status: int = 200,
    headers: dict[str, str] | None = None,
    embedding: Any = EMBEDDING,
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert "authorization" not in request.headers
        if str(request.url) == EMBEDDINGS_URL:
            return httpx.Response(200, json={"data": [embedding, {"id": "unreviewed"}]})
        assert str(request.url) == CATALOG_URL
        return httpx.Response(status, content=json.dumps(payload), headers=headers)

    monkeypatch.setattr(
        phala.httpx,
        "HTTPTransport",
        lambda **_kwargs: httpx.MockTransport(handle),
    )
    return requests


def test_phala_first_party_catalog_preserves_prices_and_route_posture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PHALA_CONFIDENTIAL_API_KEY", "unused-test-secret")
    monkeypatch.setenv("PHALA_API_KEY", "unused-test-secret")
    requests = mock_catalog(monkeypatch)
    result = phala.fetch()
    assert [str(r.url) for r in requests] == [CATALOG_URL, EMBEDDINGS_URL]
    assert result.prices[phala.PHALA_QWEN_EMBED] == phala.ModelPrice(10_000, 0)
    assert "unreviewed" not in result.prices
    assert result.fetched_url == CATALOG_URL
    tier = result.prices[MODEL_ID].tiers[0]
    assert tier.prompt_micro_per_m == 1_400_000
    assert tier.completion_micro_per_m == 4_400_000
    assert tier.prompt_cached_micro_per_m == 260_000
    row = phala._DISCOVERED_MANIFEST_ROWS[MODEL_ID]
    assert row["context_length"] == 1_048_576
    assert row["upstream_id"] == MODEL_ID
    assert row["provider_route_class"] == "standard_pass_through"

    manifest_path = tmp_path / "phala.json"
    manifest_path.write_text(json.dumps({"provider": "phala", "models": []}))
    monkeypatch.setattr(phala, "MANIFEST_PATH", manifest_path)
    phala.write_provider_manifest(result)
    manifest = json.loads(manifest_path.read_text())
    assert manifest["source"] == CATALOG_URL
    by_id = {r["id"]: r for r in manifest["models"]}
    assert by_id[MODEL_ID]["cached_input_token_price_per_m"] == 260_000
    assert by_id[phala.PHALA_QWEN_EMBED]["endpoints"] == ["embeddings"]


def test_discovered_glm_ids_need_reviewed_gateway_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The GLM family is auto-priced, but the enclave accepts exact native IDs only.
    native_ids = {
        "z-ai/glm-flash-latest": "z-ai/glm-flash-latest",
        "z-ai/glm-uncensored-latest": "phala/glm-uncensored-latest",
        "z-ai/glm-9.9": "phala/glm-9.9",
        "z-ai/glm-5.2": "z-ai/glm-5.2",
    }
    mock_catalog(monkeypatch, payload={"data": [
        {**CATALOG["data"][0], "id": native_id} for native_id in native_ids.values()
    ]})
    result = phala.fetch()
    assert native_ids.keys() <= result.prices.keys()
    manifest = tmp_path / "phala.json"
    manifest.write_text(json.dumps({"provider": "phala", "models": []}))
    monkeypatch.setattr(phala, "MANIFEST_PATH", manifest)
    phala.write_provider_manifest(result)
    rows = json.loads(manifest.read_text())["models"]
    assert native_ids.items() <= {(row["id"], row["upstream_id"]) for row in rows}
    _, endpoints = build_manifest_rows(monkeypatch, tmp_path, "phala", rows)
    assert {(e.model_id, e.usage_type) for e in endpoints.values()} == {
        ("z-ai/glm-5.2", "Credits"), ("z-ai/glm-5.2", "BYOK"),
        (phala.PHALA_QWEN_EMBED, "Credits"),
    }


def test_phala_glm_dispatch_is_specific_to_both_ids_and_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    # Independent of any account-wide key hold (one ran December 16-17).
    monkeypatch.delitem(PREPAID_PROVIDER_HOLD_REASONS, "phala", raising=False)
    assert provider_route_reviewed_hold("phala", "z-ai/glm-5.2", "phala/glm-uncensored-latest")
    assert provider_route_reviewed_hold("phala", "z-ai/glm-flash-latest", "z-ai/glm-5.2")
    assert not provider_route_reviewed_hold("phala", "z-ai/glm-4.7", "phala/glm-4.7")
    assert not provider_route_reviewed_hold("other-host", "z-ai/glm-flash-latest")


@pytest.mark.parametrize("change", [
    {"is_tee": False}, {"providers": ["other"]}, {"output_modalities": ["text"]},
    {"pricing": {}}, {"pricing": {"prompt": "0.00000001", "completion": "0.1"}},
])
def test_phala_refuses_embedding_contract_drift(monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]) -> None:
    mock_catalog(monkeypatch, embedding={**EMBEDDING, **change})
    with pytest.raises(RuntimeError, match="phala: .*embedding"):
        phala.fetch()
    assert phala._DISCOVERED_MANIFEST_ROWS == {}


@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 429, 500, 503])
def test_phala_failure_never_follows_or_falls_back_to_redpill(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    requests = mock_catalog(
        monkeypatch,
        status=status,
        headers={"location": "https://api.redpill.ai/v1/models"},
    )
    with pytest.raises(httpx.HTTPStatusError):
        phala.fetch()
    assert len(requests) == 1
    assert phala._DISCOVERED_MANIFEST_ROWS == {}


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"data": {}}, {"data": []}, {"data": [None]}, {"data": [{"id": MODEL_ID}]}],
)
def test_phala_invalid_or_unpriced_feed_cannot_replace_good_catalog(
    monkeypatch: pytest.MonkeyPatch, payload: Any, tmp_path: Path
) -> None:
    manifest_path = tmp_path / "phala.json"
    original = json.dumps({"provider": "phala", "models": [{"id": MODEL_ID}]})
    manifest_path.write_text(original)
    monkeypatch.setattr(phala, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(phala, "_DISCOVERED_MANIFEST_ROWS", {"stale": {}})
    mock_catalog(monkeypatch, payload=payload)
    with pytest.raises(RuntimeError, match="phala: /v1/models response"):
        phala.fetch()
    assert manifest_path.read_text() == original
    assert phala._DISCOVERED_MANIFEST_ROWS == {}


@pytest.mark.live_catalog
def test_phala_audit_and_committed_manifest_use_same_first_party_source() -> None:
    discovery = next(
        entry
        for entry in check_price_coverage._GLM_DISCOVERABLE_PROVIDER_APIS
        if entry[0] == "phala"
    )
    assert discovery == ("phala", CATALOG_URL, ())
    assert phala.URL == CATALOG_URL
    assert json.loads(phala.MANIFEST_PATH.read_text())["source"] == CATALOG_URL
    workflow = Path(".github/workflows/refresh-prices.yml").read_text()
    assert "PHALA_CONFIDENTIAL_API_KEY:trustedrouter-phala-confidential-api-key" not in workflow
