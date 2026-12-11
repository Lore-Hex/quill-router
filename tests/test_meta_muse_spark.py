from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
from scripts.ingest_openrouter_catalog import PROVIDER_NAME_TO_SLUG
from scripts.pricing import refresh
from trusted_router.catalog import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    MODEL_ENDPOINTS,
    MODELS,
    PROVIDERS,
)
from trusted_router.catalog_data import model_origin_for_model_id
from trusted_router.catalog_ingest import _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS
from trusted_router.providers import OPENAI_COMPATIBLE_PROVIDERS

MODEL_ID = "meta/muse-spark-1.1"
ENDPOINT_ID = f"{MODEL_ID}@meta/prepaid"


def test_muse_spark_routes_use_direct_meta_without_claiming_zdr(monkeypatch, tmp_path) -> None:
    from tests.pinned_manifests import serve_committed_route

    # Meta's committed rows, whether or not the hourly refresh has one down.
    native_ids = {f"muse-spark-{v}": f"muse-spark-{v}" for v in ("1.1", "1.2", "1.3")}
    native_ids.update({"muse-ember": "muse-ember-1.0", "muse-wonder": "muse-wonder-1.0"})
    # The independent flat-rate version becomes eligible after its promotion.
    if "meta/muse-ember-1.1@meta/prepaid" in MODEL_ENDPOINTS:
        native_ids["muse-ember-1.1"] = "muse-ember-1.1"
    for slug in native_ids:
        serve_committed_route(monkeypatch, tmp_path / slug, f"meta/{slug}@meta/prepaid")
    provider = PROVIDERS["meta"]
    assert provider.name == "Meta"
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.stores_content is True
    assert provider.provider_zero_data_retention is False
    assert provider.provider_confidential_compute is False
    assert provider.provider_e2ee is False
    assert "directly" in provider.provider_policy
    assert "OpenRouter" not in provider.provider_policy
    assert provider.provider_policy_url

    assert "meta" in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert {endpoint.model_id for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == "meta"} == {
        *(f"meta/{slug}" for slug in native_ids), "meta/muse-voice-transcribe-1.0",
    }
    for slug, native_id in native_ids.items():
        model_id = f"meta/{slug}"
        assert model_id in MODELS
        assert MODEL_ENDPOINTS[f"{model_id}@meta/prepaid"].upstream_id == native_id
        assert f"{model_id}@meta/byok" not in MODEL_ENDPOINTS
        origin = model_origin_for_model_id(model_id)
        assert origin is not None
        assert origin.country == "US"
        assert origin.lab_name == "Meta"
        assert origin.source_url
    assert not any("contributor" in key for key in MODELS if key.startswith("meta/"))
    assert f"{MODEL_ID}@meta/byok" not in MODEL_ENDPOINTS


def test_direct_meta_stays_in_automated_catalog_refresh() -> None:
    assert PROVIDER_NAME_TO_SLUG["Meta"] == "meta"
    assert "meta" in refresh.PROVIDER_SLUGS
    assert "meta" in _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS
    entries = [row for row in _DISCOVERABLE_MANIFEST_PROVIDERS if row[0] == "meta"]
    assert len(entries) == 1
    _, url, envs, normalize = entries[0]
    assert url == "https://api.meta.ai/v1/models"
    assert envs == ("META_API_KEY",)
    assert normalize("muse-spark-1.3") == "meta/muse-spark-1.3"
    assert normalize("muse-spark-1.3-contributor") is None
    assert normalize("muse-image-1.0") is None
    assert OPENAI_COMPATIBLE_PROVIDERS["meta"] == (
        ("META_API_KEY",),
        "https://api.meta.ai/v1",
    )


@pytest.mark.parametrize("version", ["1.1", "1.2", "1.3"])
def test_meta_model_page_does_not_redirect_to_retired_catalog(
    client: TestClient, version: str,
) -> None:
    path = f"/models/meta/muse-spark-{version}"
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 200
    assert f'<link rel="canonical" href="https://trustedrouter.com{path}">' in response.text
