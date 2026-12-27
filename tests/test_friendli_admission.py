from dataclasses import replace

import pytest

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog import (
    PRIVACY_TIER_ZERO_RETENTION,
    endpoint_privacy_tier,
    endpoint_zero_data_retention,
)
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.provider_contracts import credential_available_from_gateway_region
from trusted_router.routing_snapshot import _gateway_regions

GCP = ("europe-west4", "us-central1", "us-east4", "us-west1")
MODEL = "z-ai/glm-5.3"


def test_friendli_serverless_is_policy_zdr(monkeypatch, client):
    managed = serve_on_fixture_route(monkeypatch, MODEL, "friendli", author="z-ai", upstream_id="zai-org/GLM-5.3")
    byok = replace(managed, id=f"{MODEL}@friendli/byok", usage_type="BYOK")
    for route in (managed, byok):
        assert endpoint_zero_data_retention(route)
        assert endpoint_privacy_tier(route) == PRIVACY_TIER_ZERO_RETENTION

    providers = {p["id"]: p for p in client.get("/v1/providers").json()["data"]}
    friendli = providers["friendli"]
    assert friendli["provider_zero_data_retention"] is True
    assert friendli["stores_content"] is False
    assert friendli["zero_data_retention_scope"] == "provider"
    assert friendli["provider_policy_url"] == "https://learn.friendli.ai/articles/7463982206-zero-data-retention"
    assert "friendli" in {r["provider"] for r in client.get("/v1/endpoints/zdr").json()["data"]}


@pytest.mark.parametrize("provider, model, native", [
    ("friendli", MODEL, "zai-org/GLM-5.3"),
    ("phala", "moonshotai/kimi-k3", "moonshotai/kimi-k3"),
    ("phala", "phala/qwen4-35b-a3b-uncensored", "phala/qwen4-35b-a3b-uncensored"),
    ("inceptron", MODEL, "zai-org/GLM-5.3"),
    ("wandb", "deepseek/deepseek-v3.1", "deepseek-ai/DeepSeek-V3.1"),
    ("thinkingmachines", "thinkingmachines/inkling-2-small", "thinkingmachines/Inkling-2-Small:peft:262144"),
    ("chutes", "dealignai/deepseek-v4.1-flash-1214-uncensored", "dealignai/DeepSeek-V4.1-Flash-1214-UNCENSORED-TEE"),
])
@pytest.mark.parametrize("region", [*GCP, "southamerica-east1", "eu-west-1", "eu-west-3", "uaenorth", "australiaeast", ""])
def test_only_the_managed_key_needs_the_upgraded_fleet(monkeypatch, region, provider, model, native):
    managed = serve_on_fixture_route(monkeypatch, model, provider, author=model.split("/")[0], upstream_id=native)
    byok = replace(managed, id=f"{model}@{provider}/byok", usage_type="BYOK")
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    endpoints = {managed.id: managed, byok.id: byok}
    apply_gateway_admission_holds({}, endpoints)
    assert (managed.id in endpoints) == (region in GCP or region == "southamerica-east1")
    assert byok.id in endpoints
    assert credential_available_from_gateway_region(provider, "Credits", region) == (region in GCP)
    assert credential_available_from_gateway_region(provider, "BYOK", region)
    assert not credential_available_from_gateway_region(provider, "Credits", None)
    assert _gateway_regions(managed).only == GCP
    assert _gateway_regions(managed).requires_explicit_origin
    assert _gateway_regions(byok).only is None
    assert not _gateway_regions(byok).requires_explicit_origin
