"""/models pins TrustedRouter Advanced and Professional above the model list.

They are the routes customers call to use Pool's Advanced and Professional
grades. Each pinned row lists the models the route sends requests to, in the
order it tries them, and the two routes are not repeated in the list below.
"""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog_data import TIER_MODEL_ORDERS
from trusted_router.config import Settings
from trusted_router.main import create_app

PINNED = ("trustedrouter/advanced", "trustedrouter/professional")


@pytest.fixture
def page(test_settings: Settings) -> BeautifulSoup:
    settings = test_settings.model_copy(update={"rate_limit_enabled": False})
    response = TestClient(create_app(settings, init_observability=False)).get("/models")
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def test_advanced_and_professional_are_pinned_above_the_list(page: BeautifulSoup) -> None:
    table = page.select_one("[data-model-results]")
    assert table is not None
    bodies = table.find_all("tbody", recursive=False)
    pinned = [body["data-model-id"] for body in bodies if body.has_attr("data-pinned-route")]
    assert tuple(pinned) == PINNED
    models_at = [i for i, body in enumerate(bodies) if body.has_attr("data-model-card")]
    pinned_at = [i for i, body in enumerate(bodies) if body.has_attr("data-pinned-route")]
    assert max(pinned_at) < min(models_at)
    listed = {body["data-model-id"] for body in bodies if body.has_attr("data-model-card")}
    assert listed.isdisjoint(PINNED)


@pytest.mark.parametrize("route_id", PINNED)
def test_pinned_route_lists_its_models_in_order(page: BeautifulSoup, route_id: str) -> None:
    row = page.select_one(f'[data-pinned-route][data-model-id="{route_id}"]')
    assert row is not None
    members = [link["href"] for link in row.select(".models-routes-table tbody th a")]
    expected = TIER_MODEL_ORDERS[route_id]
    assert len(members) == len(expected)
    assert all(href.endswith(model_id) for href, model_id in zip(members, expected, strict=True))
    providers = row.select_one('[data-col="providers"]')
    assert providers is not None
    assert providers.get_text(strip=True) == f"{len(expected)} models"
    # Searching a member model's name finds the route.
    assert expected[0].lower() in row["data-search-text"]
