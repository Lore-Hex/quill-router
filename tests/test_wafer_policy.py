from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from trusted_router import wafer_policy
from trusted_router.catalog_data import PROVIDERS, ModelEndpoint
from trusted_router.catalog_privacy import (
    endpoint_provider_policy_url,
    endpoint_zero_data_retention,
)
from trusted_router.routes.internal.gateway import _gateway_provider_route_payload


@pytest.fixture(autouse=True)
def _clear_wafer_policy_cache() -> Iterator[None]:
    wafer_policy._wafer_zdr_index.cache_clear()
    yield
    wafer_policy._wafer_zdr_index.cache_clear()


def _set_manifest(monkeypatch, path: Path, payload: object) -> None:  # noqa: ANN001
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(wafer_policy, "WAFER_MANIFEST_PATH", path)
    wafer_policy._wafer_zdr_index.cache_clear()


def test_wafer_zdr_policy_indexes_canonical_and_native_ids(
    tmp_path: Path, monkeypatch
) -> None:  # noqa: ANN001
    path = tmp_path / "wafer.json"
    _set_manifest(
        monkeypatch,
        path,
        {
            "models": [
                {
                    "id": "moonshotai/kimi-k3",
                    "upstream_id": "Kimi-K3",
                    "zdr_supported": True,
                },
                {
                    "id": "moonshotai/kimi-k2.6",
                    "upstream_id": "Kimi-K2.6",
                    "zdr_supported": False,
                },
            ]
        },
    )

    assert wafer_policy.wafer_zdr_support("moonshotai/kimi-k3") is True
    assert wafer_policy.wafer_zdr_support("Kimi-K3") is True
    assert wafer_policy.wafer_zdr_support("Kimi-K2.6") is False
    assert wafer_policy.wafer_zdr_support("unknown/model") is None

    # The negative privacy contract must survive removal of the live route.
    standard_endpoint = ModelEndpoint(
        id="wafer-standard-fixture", model_id="moonshotai/kimi-k2.6",
        provider="wafer", usage_type="Credits", upstream_id="Kimi-K2.6",
    )
    assert endpoint_zero_data_retention(standard_endpoint) is False
    assert _gateway_provider_route_payload(standard_endpoint) == {}


def test_wafer_zdr_policy_fails_closed_on_invalid_manifest(
    tmp_path: Path, monkeypatch
) -> None:  # noqa: ANN001
    path = tmp_path / "wafer.json"
    _set_manifest(
        monkeypatch,
        path,
        {
            "models": [
                {
                    "id": "moonshotai/kimi-k3",
                    "upstream_id": "Kimi-K3",
                    "zdr_supported": "true",
                }
            ]
        },
    )

    assert wafer_policy.wafer_zdr_support("moonshotai/kimi-k3") is None


@pytest.mark.parametrize("zdr", [True, False])
def test_wafer_links_to_its_zdr_policy(tmp_path: Path, monkeypatch, zdr: bool) -> None:  # noqa: ANN001
    policy = "https://docs.wafer.ai/serverless/zero-data-retention"
    _set_manifest(monkeypatch, tmp_path / "wafer.json", {
        "models": [{"id": "fixture/model", "upstream_id": "Fixture", "zdr_supported": zdr}],
    })
    endpoint = ModelEndpoint(
        id="wafer-fixture", model_id="fixture/model",
        provider="wafer", usage_type="Credits", upstream_id="Fixture",
    )
    assert PROVIDERS["wafer"].provider_policy_url == policy
    assert endpoint_provider_policy_url(endpoint) == policy
    # The label still follows the model's own flag, whatever the policy says.
    assert endpoint_zero_data_retention(endpoint) is zdr
