"""What must hold for today's prices and models, whatever they are.

The rest of the suite reads a frozen catalog (tests/frozen_catalog.py). These
tests, and the others marked `live_catalog`, run on it too, and once more on the
files the price refresh just wrote, where a failure keeps that snapshot from
being published. So a test belongs here only if its failure is a reason to hold
back every provider's prices: customers would be charged a wrong amount,
requests would be refused, or pages would break. None of them may name a model
or a price, since providers change both every day.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from defusedxml import ElementTree
from fastapi.testclient import TestClient

from trusted_router import catalog_data
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, PROVIDERS
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.refreshed_data import FILES, directory

pytestmark = pytest.mark.live_catalog


@pytest.fixture(scope="module")
def site() -> TestClient:
    settings = Settings(environment="test", rate_limit_enabled=False)
    return TestClient(create_app(settings, init_observability=False))


def test_freshness_is_judged_as_production_judges_it() -> None:
    """On today's files by today's clock: an expired manifest's routes are not
    sold, and another provider's price is the published one."""
    live = os.environ["TR_TEST_CATALOG"] == "live"
    assert (abs(catalog_data._utc_now() - datetime.now(UTC)) < timedelta(days=1)) == live


def test_every_refreshed_file_is_whole() -> None:
    live = directory(os.environ.get("TR_TEST_CATALOG"))
    for path in [*(live / name for name in FILES), *(live / "provider_models").glob("*.json")]:
        text = path.read_text()
        assert text.endswith("\n"), path.name
        for document in text.splitlines() if path.suffix == ".jsonl" else [text]:
            json.loads(document)


def test_every_route_belongs_to_a_listed_model_and_provider() -> None:
    assert len(MODEL_ENDPOINTS) > 500, "most of the catalog is gone"
    for endpoint in MODEL_ENDPOINTS.values():
        assert endpoint.model_id in MODELS, endpoint.id
        assert endpoint.provider in PROVIDERS, endpoint.id


def test_no_route_has_a_negative_price() -> None:
    for endpoint in MODEL_ENDPOINTS.values():
        prices = {name: value for name, value in vars(endpoint).items()
                  if "price" in name and isinstance(value, int)}
        assert prices and all(value >= 0 for value in prices.values()), (endpoint.id, prices)


def test_the_model_list_is_not_cut_short(site: TestClient) -> None:
    assert len(site.get("/v1/models").json()["data"]) > 200, "most of the models are gone"


def test_the_model_list_is_small_enough_for_its_strictest_reader(site: TestClient) -> None:
    from tests.test_models_list_projection import OPENCLAW_DECODED_CATALOG_CAP

    assert len(site.get("/v1/models").content) < OPENCLAW_DECODED_CATALOG_CAP


@pytest.mark.parametrize("sitemap", ["models", "providers"])
def test_every_model_and_provider_page_renders(site: TestClient, sitemap: str) -> None:
    listed = ElementTree.fromstring(site.get(f"/sitemap-{sitemap}.xml").content)
    pages = [urlsplit(node.text).path for node in listed.iter() if node.tag.endswith("}loc")]
    assert len(pages) > 20, "most of the pages are gone"
    broken = {page: status for page in pages if (status := site.get(page).status_code) != 200}
    assert broken == {}
