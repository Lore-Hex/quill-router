"""Cloudflare and Neurometric Flash 1017 need a gateway that accepts their final usage chunk."""

from dataclasses import replace

import pytest

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.routing_snapshot import _gateway_regions

GCP = ("europe-west4", "us-central1", "us-east4", "us-west1")
MODEL = "deepseek/deepseek-v4.1-flash-1017"


@pytest.mark.parametrize("provider, native, limited", [
    ("cloudflare-workers-ai", "@cf/deepseek-ai/deepseek-v4.1-flash-1017", True),
    ("neurometric", MODEL, True),
    ("deepseek", "deepseek-v4.1-flash-1017", False),
])
def test_only_the_two_trailer_providers_are_limited_to_gcp(monkeypatch, provider, native, limited):
    managed = serve_on_fixture_route(monkeypatch, MODEL, provider, author="deepseek", upstream_id=native)
    byok = replace(managed, id=f"{MODEL}@{provider}/byok", usage_type="BYOK")
    for route in (managed, byok):
        regions = _gateway_regions(route)
        assert regions.only == (GCP if limited else None)
        assert regions.requires_explicit_origin is limited


@pytest.mark.parametrize("region, listed", [
    *((region, True) for region in (*GCP, "southamerica-east1")),
    *((region, False) for region in ("eu-west-1", "eu-west-3", "uaenorth", "australiaeast", "")),
])
@pytest.mark.parametrize("provider, native", [
    ("cloudflare-workers-ai", "@cf/deepseek-ai/deepseek-v4.1-flash-1017"),
    ("neurometric", MODEL),
])
def test_catalog_lists_the_routes_only_where_the_gateway_serves_them(monkeypatch, region, listed, provider, native):
    managed = serve_on_fixture_route(monkeypatch, MODEL, provider, author="deepseek", upstream_id=native)
    other = replace(managed, id=f"{MODEL}@deepseek/prepaid", provider="deepseek")
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    endpoints = {managed.id: managed, other.id: other}
    apply_gateway_admission_holds({}, endpoints)
    assert (managed.id in endpoints) is listed
    assert other.id in endpoints
