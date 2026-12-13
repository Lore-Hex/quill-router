"""Provider-reported tiers must not select another provider's tariff."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.pinned_manifests import serve_manifest_rows
from trusted_router.catalog import MODEL_ENDPOINTS, endpoint_for_id
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.pricing import _flat_tier
from trusted_router.routes.internal import gateway
from trusted_router.routes.internal.gateway import _endpoint_cost_microdollars
from trusted_router.services.settle_outbox_drain import spanner_settle_outbox
from trusted_router.stage_d import billing_pricing_snapshot
from trusted_router.storage import STORE, configure_store
from trusted_router.typed_balance import live_credit_summary


@pytest.mark.parametrize("provider", ["atlas-cloud", "anthropic", "vertex", "together"])
def test_priority_report_preserves_non_openai_endpoint_tariff(provider: str) -> None:
    endpoint = ModelEndpoint(
        id=f"tier-regression:{provider}", model_id="openai/gpt-5.6-sol",
        provider=provider, usage_type="credits",
        prompt_price_microdollars_per_million_tokens=2_000_000,
        completion_price_microdollars_per_million_tokens=4_000_000,
    )
    kwargs = {"cache_read_tokens": 100, "cache_creation_tokens": 20}
    ordinary = _endpoint_cost_microdollars(endpoint, 500, 30, **kwargs)
    # The publisher in model_id is not the billing provider. This must not
    # dispatch to OpenAI's premium tariff even for an OpenAI model name.
    assert ordinary > 0
    assert _endpoint_cost_microdollars(
        endpoint, 500, 30, service_tier="priority", **kwargs
    ) == ordinary


@pytest.fixture
def atlas_route(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Pinned from Atlas's 2026-09-30 /v1/models tariff, not hourly live data.
    serve_manifest_rows(monkeypatch, tmp_path, "atlas-cloud", [{
        "id": "openai/gpt-5.6-sol-az", "upstream_id": "openai/gpt-5.6-sol-az",
        "display_name": "GPT 5.6 Sol", "model_type": "chat", "status": 1,
        "input_modalities": ["text"], "output_modalities": ["text"],
        "endpoints": ["chat/completions"], "context_length": 1050000,
        "max_output_tokens": 131072, "input_token_price_per_m": 5_000_000,
        "output_token_price_per_m": 30_000_000,
        "cached_input_token_price_per_m": 500_000,
    }])


@pytest.mark.usefixtures("atlas_route")
@pytest.mark.parametrize("backend", ["memory", "spanner"])
@pytest.mark.parametrize("operation", ["settle", "refund"])
def test_atlas_priority_finalizes_once_at_its_own_price(backend: str, operation: str) -> None:
    if backend == "spanner":
        store, _ = make_fake_store(
            request_record_write_mode="typed", generation_records_enabled=True,
        )
        configure_store(store)
    app = create_app(
        Settings(environment="test"), configure_store_arg=backend == "memory",
        init_observability=False,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        workspace = STORE.create_workspace(
            "tier-owner", "tier-regression", trial_credit_microdollars=1_000_000,
        )
        _raw, key = STORE.create_api_key(
            workspace_id=workspace.id, name="tier-regression", creator_user_id="tier-owner",
        )
        authorize = client.post("/v1/internal/gateway/authorize", json={
            "api_key_hash": key.hash, "model": "openai/gpt-5.6-sol-az",
            "provider": {"only": ["atlas-cloud"], "allow_fallbacks": False},
            "estimated_input_tokens": 1_000, "max_output_tokens": 100,
        })
        assert authorize.status_code == 200, authorize.text
        auth = authorize.json()["data"]
        assert auth["provider"] == "atlas-cloud"
        endpoint = endpoint_for_id(auth["endpoint_id"])
        assert endpoint is not None
        authorization = STORE.get_gateway_authorization(auth["authorization_id"])
        assert authorization is not None
        before = live_credit_summary(authorization.workspace_id)
        assert before is not None
        usage_before = before["total_usage"]
        # OpenAI-compatible input count includes its cached subset.
        expected = _endpoint_cost_microdollars(
            endpoint, 100, 20, cache_read_tokens=900, effective_at=authorization.created_at,
        ) if operation == "settle" else 0
        body = {
            "authorization_id": auth["authorization_id"],
            "actual_input_tokens": 1_000, "actual_output_tokens": 20,
            "cache_read_input_tokens": 900, "service_tier": "priority",
            "request_id": f"tier-{backend}-{operation}", "elapsed_seconds": 1.0,
        }
        first = client.post(f"/v1/internal/gateway/{operation}", json=body)
        assert first.status_code == 200, first.text
        assert first.json()["data"]["cost_microdollars"] == expected
        after = live_credit_summary(authorization.workspace_id)
        assert after is not None
        assert after["total_usage"] - usage_before == expected
        assert after["reserved"] == 0
        replay = client.post(f"/v1/internal/gateway/{operation}", json=body)
        assert replay.status_code == 200, replay.text
        replay_account = live_credit_summary(authorization.workspace_id)
        assert replay_account is not None
        assert replay_account["total_usage"] == usage_before + expected
        assert replay_account["reserved"] == 0
        if operation == "settle":
            generation = STORE.get_generation(first.json()["data"]["generation_id"])
            assert generation is not None
            assert generation.provider == "atlas-cloud"
            assert generation.tokens_prompt == 1_000
            assert generation.tokens_completion == 20


@pytest.fixture
def settle_outbox_enabled() -> bool:
    return False


@pytest.fixture
def priority_settle_client(
    monkeypatch: pytest.MonkeyPatch, settle_outbox_enabled: bool,
) -> Iterator[tuple[TestClient, Any]]:
    store, _ = make_fake_store(
        request_record_write_mode="typed", generation_records_enabled=True,
    )
    configure_store(store)
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kw: True)
    app = create_app(
        Settings(
            environment="test",
            stage_d_eligibility_enabled=True,
            stage_d_pilot_workspace_ids="",
            settle_outbox_enabled=settle_outbox_enabled,
        ),
        configure_store_arg=False,
        init_observability=False,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        workspace = STORE.create_workspace(
            "tier-owner", "tier-priority", trial_credit_microdollars=1_000_000,
        )
        _raw, key = STORE.create_api_key(
            workspace_id=workspace.id, name="tier-priority", creator_user_id="tier-owner",
        )
        yield client, key


def test_direct_priority_without_tariff_settles_at_standard_price(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "openai", author="openai",
        upstream_id="gpt-5.5",
        prompt_price_microdollars_per_million_tokens=5_275_000,
        completion_price_microdollars_per_million_tokens=31_650_000,
        price_tiers=_flat_tier(5_275_000, 31_650_000, 527_500),
    )
    client, key = priority_settle_client
    authorize = client.post("/v1/internal/gateway/authorize", json={
        "api_key_hash": key.hash, "model": "openai/gpt-5.5",
        "provider": {"only": ["openai"], "allow_fallbacks": False},
        "estimated_input_tokens": 1_000, "max_output_tokens": 200, "stream": False,
    })
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert billing_pricing_snapshot(authorization) is None
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Standard rates: 5_275_000 uncached, 527_500 cached, 31_650_000 output per million.
    # 200 uncached = 1_055, 800 cached = 422, 200 output = 6_330; total = 7_807.
    expected = 7_807
    settle = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": 1_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 800, "service_tier": "priority",
        "request_id": "tier-direct-no-tariff", "elapsed_seconds": 1.0,
    })
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0


def test_direct_priority_without_tariff_refund_releases_hold(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "openai", author="openai",
        upstream_id="gpt-5.5",
        prompt_price_microdollars_per_million_tokens=5_275_000,
        completion_price_microdollars_per_million_tokens=31_650_000,
        price_tiers=_flat_tier(5_275_000, 31_650_000, 527_500),
    )
    client, key = priority_settle_client
    authorize = client.post("/v1/internal/gateway/authorize", json={
        "api_key_hash": key.hash, "model": "openai/gpt-5.5",
        "provider": {"only": ["openai"], "allow_fallbacks": False},
        "estimated_input_tokens": 1_000, "max_output_tokens": 200, "stream": False,
    })
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert billing_pricing_snapshot(authorization) is None
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Standard hold: 1_000 input at 5_275_000/M = 5_275, 200 output at 31_650_000/M = 6_330; total = 11_605.
    assert before["reserved"] == 11_605
    refund_body = {
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": 0, "actual_output_tokens": 0,
        "service_tier": "priority",
        "request_id": "tier-direct-no-tariff-refund", "elapsed_seconds": 1.0,
    }
    refund = client.post("/v1/internal/gateway/refund", json=refund_body)
    assert refund.status_code == 200, refund.text
    assert refund.json()["data"]["cost_microdollars"] == 0
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] == before["total_usage"]
    assert after["reserved"] == 0
    row = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row is not None
    assert row.settled is True
    replay = client.post("/v1/internal/gateway/refund", json=refund_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["cost_microdollars"] == 0
    after_replay = live_credit_summary(authorization.workspace_id)
    assert after_replay is not None
    assert after_replay["total_usage"] == before["total_usage"]
    assert after_replay["reserved"] == 0


def test_direct_priority_without_tariff_and_snapshot_charges_snapshot_price(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "openai", author="openai",
        upstream_id="gpt-5.5",
        prompt_price_microdollars_per_million_tokens=5_275_000,
        completion_price_microdollars_per_million_tokens=31_650_000,
        price_tiers=_flat_tier(5_275_000, 31_650_000, 527_500),
    )
    client, key = priority_settle_client
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        headers={"x-tr-boot-auth": "kid=tier-test,sig=x"},
        json={
            "api_key_hash": key.hash, "model": "openai/gpt-5.5",
            "provider": {"only": ["openai"], "allow_fallbacks": False},
            "estimated_input_tokens": 1_000, "max_output_tokens": 200,
            "stream": True, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert billing_pricing_snapshot(authorization) is not None
    monkeypatch.setitem(
        MODEL_ENDPOINTS,
        auth["endpoint_id"],
        replace(
            MODEL_ENDPOINTS[auth["endpoint_id"]],
            prompt_price_microdollars_per_million_tokens=9_000_000,
            price_tiers=_flat_tier(9_000_000, 31_650_000, 527_500),
        ),
    )
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Snapshot rates: 5_275_000 uncached, 527_500 cached, 31_650_000 output per million.
    # 200 uncached = 1_055, 800 cached = 422, 200 output = 6_330; total = 7_807.
    # Live refreshed rates (9_000_000 uncached) would give 1_800 + 422 + 6_330 = 8_552.
    expected = 7_807
    settle = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": 1_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 800, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-direct-no-tariff-snapshot", "elapsed_seconds": 1.0,
    })
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0


def test_direct_priority_with_tariff_and_snapshot_matches_without_snapshot(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "openai", author="openai",
        upstream_id="gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=12_660_000,
        price_tiers=_flat_tier(2_110_000, 12_660_000, 211_000),
    )
    client, key = priority_settle_client
    headers = {"x-tr-boot-auth": "kid=tier-test,sig=x"}
    auth_with = client.post(
        "/v1/internal/gateway/authorize",
        headers=headers,
        json={
            "api_key_hash": key.hash, "model": "openai/gpt-5.6-terra",
            "provider": {"only": ["openai"], "allow_fallbacks": False},
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": True, "route_type": "chat.completions",
        },
    )
    assert auth_with.status_code == 200, auth_with.text
    with_data = auth_with.json()["data"]
    with_row = STORE.get_gateway_authorization(with_data["authorization_id"])
    assert with_row is not None
    assert billing_pricing_snapshot(with_row) is not None

    auth_without = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key.hash, "model": "openai/gpt-5.6-terra",
            "provider": {"only": ["openai"], "allow_fallbacks": False},
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": False, "route_type": "chat.completions",
        },
    )
    assert auth_without.status_code == 200, auth_without.text
    without_data = auth_without.json()["data"]
    without_row = STORE.get_gateway_authorization(without_data["authorization_id"])
    assert without_row is not None
    assert billing_pricing_snapshot(without_row) is None

    # Priority rates: 5_275_000 uncached, 527_500 cached, 31_650_000 output per million.
    # 1_000 uncached = 5_275, 2_000 cached = 1_055, 200 output = 6_330; total = 12_660.
    # Standard rates (2_110_000 / 211_000 / 12_660_000) would give 5_064.
    expected = 12_660
    settle_with = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": with_data["authorization_id"],
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-direct-with-snapshot", "elapsed_seconds": 1.0,
    })
    assert settle_with.status_code == 200, settle_with.text
    settle_without = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": without_data["authorization_id"],
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-direct-without-snapshot", "elapsed_seconds": 1.0,
    })
    assert settle_without.status_code == 200, settle_without.text
    with_cost = settle_with.json()["data"]["cost_microdollars"]
    without_cost = settle_without.json()["data"]["cost_microdollars"]
    assert with_cost == expected
    assert without_cost == expected
    assert with_cost == without_cost


def test_reseller_priority_with_snapshot_charges_snapshot_price(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "atlas-cloud", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=10_550_000,
        price_tiers=_flat_tier(2_110_000, 10_550_000, 211_000),
    )
    client, key = priority_settle_client
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        headers={"x-tr-boot-auth": "kid=tier-test,sig=x"},
        json={
            "api_key_hash": key.hash, "model": "openai/gpt-5.6-terra",
            "provider": {"only": ["atlas-cloud"], "allow_fallbacks": False},
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": True, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    assert auth["provider"] == "atlas-cloud"
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert billing_pricing_snapshot(authorization) is not None
    monkeypatch.setitem(
        MODEL_ENDPOINTS,
        auth["endpoint_id"],
        replace(
            MODEL_ENDPOINTS[auth["endpoint_id"]],
            prompt_price_microdollars_per_million_tokens=9_000_000,
            price_tiers=_flat_tier(9_000_000, 10_550_000, 211_000),
        ),
    )
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Snapshot rates: 2_110_000 uncached, 211_000 cached, 10_550_000 output per million.
    # 1_000 uncached = 2_110, 2_000 cached = 422, 200 output = 2_110; total = 4_642.
    # Live refreshed rates would give 11_532; direct priority rates would give 12_660.
    expected = 4_642
    settle = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-reseller-snapshot", "elapsed_seconds": 1.0,
    })
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0


def _authorize_reseller_with_direct_fallback(
    priority_settle_client: tuple[TestClient, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_snapshot: bool = False,
) -> tuple[TestClient, dict[str, Any], Any, ModelEndpoint, ModelEndpoint]:
    drop_routes(monkeypatch, "openai/gpt-5.5")
    drop_routes(monkeypatch, "openai/gpt-5.6-terra")
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "together", author="openai",
        upstream_id="openai/gpt-5.5",
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=3_000_000,
        price_tiers=_flat_tier(1_000_000, 3_000_000, 100_000),
    )
    reseller_fallback = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "together", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=10_550_000,
        price_tiers=_flat_tier(2_110_000, 10_550_000, 211_000),
    )
    direct_fallback = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "openai", author="openai",
        upstream_id="gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=12_660_000,
        price_tiers=_flat_tier(2_110_000, 12_660_000, 211_000),
    )
    client, key = priority_settle_client
    headers = {"x-tr-boot-auth": "kid=tier-test,sig=x"} if with_snapshot else {}
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        headers=headers,
        json={
            "api_key_hash": key.hash,
            "model": "openai/gpt-5.5",
            "models": ["openai/gpt-5.5", "openai/gpt-5.6-terra"],
            "provider": {"only": ["together"]},
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": with_snapshot, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert (billing_pricing_snapshot(authorization) is not None) is with_snapshot
    assert reseller_fallback.id in authorization.candidate_endpoint_ids
    assert direct_fallback.id not in authorization.candidate_endpoint_ids
    return client, auth, authorization, reseller_fallback, direct_fallback


@pytest.mark.parametrize("settle_outbox_enabled", [False, True])
@pytest.mark.parametrize("with_snapshot", [True, False])
def test_reseller_missing_fallback_model_only_priority_does_not_bill_direct(
    priority_settle_client: tuple[TestClient, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    with_snapshot: bool,
    settle_outbox_enabled: bool,
) -> None:
    client, auth, authorization, reseller_fallback, direct_fallback = (
        _authorize_reseller_with_direct_fallback(
            priority_settle_client, monkeypatch, with_snapshot=with_snapshot,
        )
    )
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Reseller hold: 3_000 input at 2_110_000/M = 6_330, 200 output at 10_550_000/M = 2_110; total = 8_440.
    # Falling through to the unlisted direct endpoint billed 12_660 (5_275 + 1_055 + 6_330) without a snapshot.
    # Restored reseller price: 1_000 uncached = 2_110, 2_000 cached = 422, 200 output = 2_110; total = 4_642.
    assert before["reserved"] == 8_440
    settle_body = {
        "authorization_id": auth["authorization_id"],
        "selected_model": "openai/gpt-5.6-terra",
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": f"tier-reseller-fallback-missing-{with_snapshot}", "elapsed_seconds": 1.0,
    }
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.delitem(MODEL_ENDPOINTS, reseller_fallback.id)
        assert direct_fallback.id in MODEL_ENDPOINTS
        settle = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert settle.status_code == 503, settle.text
    assert settle.headers["retry-after"] == "1"
    assert any(
        "billing.settle_endpoint_not_in_this_catalog" in record.getMessage()
        and reseller_fallback.id in record.getMessage()
        for record in caplog.records
    )
    after_503 = live_credit_summary(authorization.workspace_id)
    assert after_503 is not None
    assert after_503["total_usage"] == before["total_usage"]
    assert after_503["reserved"] == before["reserved"]
    row = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row is not None
    assert row.settled is False
    assert spanner_settle_outbox().get(auth["authorization_id"], "settle") is None

    expected = 4_642
    retried = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert retried.status_code == 200, retried.text
    assert retried.json()["data"]["cost_microdollars"] == expected
    after_retry = live_credit_summary(authorization.workspace_id)
    assert after_retry is not None
    assert after_retry["total_usage"] - before["total_usage"] == expected
    assert after_retry["reserved"] == 0
    row_after = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row_after is not None
    assert row_after.settled is True
    intent = spanner_settle_outbox().get(auth["authorization_id"], "settle")
    assert (intent is not None) is settle_outbox_enabled
    if intent is not None:
        assert intent.actual_cost_micro == expected
    replay = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["cost_microdollars"] == expected
    after_replay = live_credit_summary(authorization.workspace_id)
    assert after_replay is not None
    assert after_replay["total_usage"] - before["total_usage"] == expected
    assert after_replay["reserved"] == 0


@pytest.mark.parametrize("settle_outbox_enabled", [False, True])
def test_reseller_missing_fallback_without_tariff_or_snapshot_returns_503_then_charges_reseller(
    priority_settle_client: tuple[TestClient, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    settle_outbox_enabled: bool,
) -> None:
    drop_routes(monkeypatch, "openai/gpt-5.5")
    drop_routes(monkeypatch, "openai/gpt-5.6-terra")
    serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "together", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=3_000_000,
        price_tiers=_flat_tier(1_000_000, 3_000_000, 100_000),
    )
    reseller_fallback = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "together", author="openai",
        upstream_id="openai/gpt-5.5",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=10_550_000,
        price_tiers=_flat_tier(2_110_000, 10_550_000, 211_000),
    )
    direct_fallback = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "openai", author="openai",
        upstream_id="gpt-5.5",
        prompt_price_microdollars_per_million_tokens=5_275_000,
        completion_price_microdollars_per_million_tokens=31_650_000,
        price_tiers=_flat_tier(5_275_000, 31_650_000, 527_500),
    )
    client, key = priority_settle_client
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key.hash,
            "model": "openai/gpt-5.6-terra",
            "models": ["openai/gpt-5.6-terra", "openai/gpt-5.5"],
            "provider": {"only": ["together"]},
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": False, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert billing_pricing_snapshot(authorization) is None
    assert reseller_fallback.id in authorization.candidate_endpoint_ids
    assert direct_fallback.id not in authorization.candidate_endpoint_ids

    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Reseller hold: 3_000 input at 2_110_000/M = 6_330, 200 output at 10_550_000/M = 2_110; total = 8_440.
    # Falling through to the unlisted direct endpoint billed standard rates:
    # 2_000 uncached at 5_275_000/M = 10_550, 1_000 cached at 527_500/M = 528 (half-up),
    # 200 output at 31_650_000/M = 6_330; total = 17_408.
    # Restored reseller price: 2_000 uncached at 2_110_000/M = 4_220,
    # 1_000 cached at 211_000/M = 211, 200 output at 10_550_000/M = 2_110; total = 6_541.
    assert before["reserved"] == 8_440
    settle_body = {
        "authorization_id": auth["authorization_id"],
        "selected_model": "openai/gpt-5.5",
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 1_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-reseller-fallback-no-tariff-missing", "elapsed_seconds": 1.0,
    }
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.delitem(MODEL_ENDPOINTS, reseller_fallback.id)
        assert direct_fallback.id in MODEL_ENDPOINTS
        settle = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert settle.status_code == 503, settle.text
    assert settle.headers["retry-after"] == "1"
    assert any(
        "billing.settle_endpoint_not_in_this_catalog" in record.getMessage()
        and reseller_fallback.id in record.getMessage()
        for record in caplog.records
    )
    after_503 = live_credit_summary(authorization.workspace_id)
    assert after_503 is not None
    assert after_503["total_usage"] == before["total_usage"]
    assert after_503["reserved"] == before["reserved"]
    row = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row is not None
    assert row.settled is False
    assert spanner_settle_outbox().get(auth["authorization_id"], "settle") is None

    expected = 6_541
    retried = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert retried.status_code == 200, retried.text
    assert retried.json()["data"]["cost_microdollars"] == expected
    after_retry = live_credit_summary(authorization.workspace_id)
    assert after_retry is not None
    assert after_retry["total_usage"] - before["total_usage"] == expected
    assert after_retry["reserved"] == 0
    row_after = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row_after is not None
    assert row_after.settled is True
    intent = spanner_settle_outbox().get(auth["authorization_id"], "settle")
    assert (intent is not None) is settle_outbox_enabled
    if intent is not None:
        assert intent.actual_cost_micro == expected
    replay = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["cost_microdollars"] == expected
    after_replay = live_credit_summary(authorization.workspace_id)
    assert after_replay is not None
    assert after_replay["total_usage"] - before["total_usage"] == expected
    assert after_replay["reserved"] == 0


@pytest.mark.parametrize("settle_outbox_enabled", [False, True])
def test_reseller_missing_fallback_standard_tier_settles_at_model_default(
    priority_settle_client: tuple[TestClient, Any],
    monkeypatch: pytest.MonkeyPatch,
    settle_outbox_enabled: bool,
) -> None:
    client, auth, authorization, reseller_fallback, direct_fallback = (
        _authorize_reseller_with_direct_fallback(
            priority_settle_client, monkeypatch, with_snapshot=False,
        )
    )
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    assert before["reserved"] == 8_440
    # Model default standard rates: 2_110_000 uncached, 211_000 cached, 12_660_000 output per million.
    # 1_000 uncached = 2_110, 2_000 cached = 422, 200 output = 2_532; total = 5_064.
    expected = 5_064
    with monkeypatch.context() as patch:
        patch.delitem(MODEL_ENDPOINTS, reseller_fallback.id)
        assert direct_fallback.id in MODEL_ENDPOINTS
        settle = client.post("/v1/internal/gateway/settle", json={
            "authorization_id": auth["authorization_id"],
            "selected_model": "openai/gpt-5.6-terra",
            "actual_input_tokens": 3_000, "actual_output_tokens": 200,
            "cache_read_input_tokens": 2_000, "service_tier": "default",
            "route_type": "chat.completions",
            "request_id": "tier-reseller-fallback-missing-standard", "elapsed_seconds": 1.0,
        })
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0
    intent = spanner_settle_outbox().get(auth["authorization_id"], "settle")
    assert (intent is not None) is settle_outbox_enabled


@pytest.mark.parametrize("settle_outbox_enabled", [False, True])
@pytest.mark.parametrize("service_tier", ["priority", None])
def test_reseller_missing_fallback_refund_succeeds_and_releases_hold(
    priority_settle_client: tuple[TestClient, Any],
    monkeypatch: pytest.MonkeyPatch,
    service_tier: str | None,
    settle_outbox_enabled: bool,
) -> None:
    client, auth, authorization, reseller_fallback, direct_fallback = (
        _authorize_reseller_with_direct_fallback(
            priority_settle_client, monkeypatch, with_snapshot=False,
        )
    )
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    assert before["reserved"] == 8_440
    refund_body: dict[str, Any] = {
        "authorization_id": auth["authorization_id"],
        "selected_model": "openai/gpt-5.6-terra",
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "route_type": "chat.completions",
        "request_id": f"tier-reseller-fallback-missing-refund-{service_tier}",
        "elapsed_seconds": 1.0,
    }
    if service_tier is not None:
        refund_body["service_tier"] = service_tier
    with monkeypatch.context() as patch:
        patch.delitem(MODEL_ENDPOINTS, reseller_fallback.id)
        assert direct_fallback.id in MODEL_ENDPOINTS
        refund = client.post("/v1/internal/gateway/refund", json=refund_body)
    assert refund.status_code == 200, refund.text
    assert refund.json()["data"]["cost_microdollars"] == 0
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] == before["total_usage"]
    assert after["reserved"] == 0
    row = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row is not None
    assert row.settled is True
    intent = spanner_settle_outbox().get(auth["authorization_id"], "refund")
    assert (intent is not None) is settle_outbox_enabled


@pytest.mark.parametrize("settle_outbox_enabled", [False, True])
@pytest.mark.parametrize("operation", ["settle", "refund"])
def test_retired_fallback_endpoint_model_only_terminal_uses_surviving_default(
    priority_settle_client: tuple[TestClient, Any],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    settle_outbox_enabled: bool,
) -> None:
    drop_routes(monkeypatch, "openai/gpt-5.5")
    drop_routes(monkeypatch, "openai/gpt-5.6-terra")
    primary = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.5", "together", author="openai",
        upstream_id="openai/gpt-5.5",
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=3_000_000,
        price_tiers=_flat_tier(1_000_000, 3_000_000, 100_000),
    )
    retiring_fallback = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "together", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=10_550_000,
        price_tiers=_flat_tier(2_110_000, 10_550_000, 211_000),
    )
    surviving_default = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "atlas-cloud", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=3_000_000,
        completion_price_microdollars_per_million_tokens=12_000_000,
        price_tiers=_flat_tier(3_000_000, 12_000_000, 300_000),
    )
    client, key = priority_settle_client
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key.hash,
            "model": "openai/gpt-5.5",
            "models": ["openai/gpt-5.5", "openai/gpt-5.6-terra"],
            "provider": {"only": ["together"]},
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": False, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert authorization.candidate_endpoint_ids == [primary.id, retiring_fallback.id]
    assert surviving_default.id not in authorization.candidate_endpoint_ids
    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    assert before["reserved"] == 8_440
    # Surviving default rates: 3_000_000 uncached, 300_000 cached, 12_000_000 output per million.
    # 1_000 uncached = 3_000, 2_000 cached = 600, 200 output = 2_400; total = 6_000.
    expected = 6_000 if operation == "settle" else 0
    with monkeypatch.context() as patch:
        patch.delitem(MODEL_ENDPOINTS, retiring_fallback.id)
        assert surviving_default.id in MODEL_ENDPOINTS
        terminal = client.post(f"/v1/internal/gateway/{operation}", json={
            "authorization_id": auth["authorization_id"],
            "selected_model": "openai/gpt-5.6-terra",
            "actual_input_tokens": 3_000, "actual_output_tokens": 200,
            "cache_read_input_tokens": 2_000, "route_type": "chat.completions",
            "request_id": f"tier-retired-fallback-{operation}", "elapsed_seconds": 1.0,
        })
    assert terminal.status_code == 200, terminal.text
    assert terminal.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0
    row = STORE.get_gateway_authorization(auth["authorization_id"])
    assert row is not None
    assert row.settled is True
    intent = spanner_settle_outbox().get(auth["authorization_id"], operation)
    assert (intent is not None) is settle_outbox_enabled


def test_authorized_secondary_direct_endpoint_priority_with_snapshot_charges_priority(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_routes(monkeypatch, "openai/gpt-5.6-terra")
    reseller = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "atlas-cloud", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=10_550_000,
        price_tiers=_flat_tier(2_110_000, 10_550_000, 211_000),
    )
    direct = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "openai", author="openai",
        upstream_id="gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=12_660_000,
        price_tiers=_flat_tier(2_110_000, 12_660_000, 211_000),
    )
    client, key = priority_settle_client
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        headers={"x-tr-boot-auth": "kid=tier-test,sig=x"},
        json={
            "api_key_hash": key.hash,
            "model": "openai/gpt-5.6-terra",
            "provider": {
                "order": ["atlas-cloud", "openai"],
                "only": ["atlas-cloud", "openai"],
                "allow_fallbacks": True,
            },
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": True, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert billing_pricing_snapshot(authorization) is not None
    assert authorization.endpoint_id == reseller.id
    assert authorization.candidate_endpoint_ids == [reseller.id, direct.id]

    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Priority rates: 5_275_000 uncached, 527_500 cached, 31_650_000 output per million.
    # 1_000 uncached = 5_275, 2_000 cached = 1_055, 200 output = 6_330; total = 12_660.
    # Direct snapshot rates (2_110_000 / 211_000 / 12_660_000) would give 5_064.
    expected = 12_660
    settle = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"],
        "selected_endpoint": direct.id,
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-secondary-direct-snapshot", "elapsed_seconds": 1.0,
    })
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0


def test_primary_omitted_from_candidates_priority_settle_charges_priority(
    priority_settle_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_routes(monkeypatch, "openai/gpt-5.6-terra")
    direct = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "openai", author="openai",
        upstream_id="gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=12_660_000,
        price_tiers=_flat_tier(2_110_000, 12_660_000, 211_000),
    )
    reseller = serve_on_fixture_route(
        monkeypatch, "openai/gpt-5.6-terra", "atlas-cloud", author="openai",
        upstream_id="openai/gpt-5.6-terra",
        prompt_price_microdollars_per_million_tokens=2_110_000,
        completion_price_microdollars_per_million_tokens=10_550_000,
        price_tiers=_flat_tier(2_110_000, 10_550_000, 211_000),
    )
    client, key = priority_settle_client
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        headers={"x-tr-boot-auth": "kid=tier-test,sig=x"},
        json={
            "api_key_hash": key.hash,
            "model": "openai/gpt-5.6-terra",
            "provider": {
                "order": ["openai", "atlas-cloud"],
                "only": ["openai", "atlas-cloud"],
                "allow_fallbacks": True,
            },
            "estimated_input_tokens": 3_000, "max_output_tokens": 200,
            "stream": True, "route_type": "chat.completions",
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    record = STORE._database.gateway_authorizations[auth["authorization_id"]]
    payload = json.loads(record["payload"])
    payload["candidate_endpoint_ids"] = [reseller.id]
    record["payload"] = json.dumps(payload)
    authorization = STORE.get_gateway_authorization(auth["authorization_id"])
    assert authorization is not None
    assert authorization.endpoint_id == direct.id
    assert authorization.candidate_endpoint_ids == [reseller.id]
    assert billing_pricing_snapshot(authorization) is not None

    before = live_credit_summary(authorization.workspace_id)
    assert before is not None
    # Priority rates: 5_275_000 uncached, 527_500 cached, 31_650_000 output per million.
    # 1_000 uncached = 5_275, 2_000 cached = 1_055, 200 output = 6_330; total = 12_660.
    expected = 12_660
    settle = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": 3_000, "actual_output_tokens": 200,
        "cache_read_input_tokens": 2_000, "service_tier": "priority",
        "route_type": "chat.completions",
        "request_id": "tier-primary-omitted-from-candidates", "elapsed_seconds": 1.0,
    })
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["cost_microdollars"] == expected
    after = live_credit_summary(authorization.workspace_id)
    assert after is not None
    assert after["total_usage"] - before["total_usage"] == expected
    assert after["reserved"] == 0
