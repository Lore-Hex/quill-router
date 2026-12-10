"""/models lists only models a request can use, using the API catalog's own test.

A model no provider serves is left out. A model that works only with the
customer's own provider key says so instead of showing "0 providers".
"""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.catalog import _current_catalog_payload


@pytest.fixture
def page(test_settings: Settings) -> BeautifulSoup:
    settings = test_settings.model_copy(update={"rate_limit_enabled": False})
    response = TestClient(create_app(settings, init_observability=False)).get("/models")
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def _flags() -> dict[str, tuple[bool, bool]]:
    return {
        str(row["id"]): (
            bool(row["trustedrouter"].get("prepaid_available")),
            bool(row["trustedrouter"].get("byok_available")),
        )
        for row in _current_catalog_payload().shapes
    }


def test_every_listed_model_is_callable(page: BeautifulSoup) -> None:
    flags = _flags()
    listed = [row["data-model-id"] for row in page.select("[data-model-card], [data-pinned-route]")]
    assert listed
    assert [model_id for model_id in listed if not any(flags.get(model_id, ()))] == []
    assert len(listed) == sum(1 for value in flags.values() if any(value))


def test_no_model_shows_zero_providers(page: BeautifulSoup) -> None:
    for row in page.select("[data-model-card]"):
        cell = row.select_one('[data-col="providers"]')
        assert cell is not None
        assert cell.get_text(strip=True) != "0", row["data-model-id"]
        assert "0 providers" not in row.get_text(" ", strip=True), row["data-model-id"]


def test_own_key_models_say_so(page: BeautifulSoup) -> None:
    own_key = [model_id for model_id, (credits, byok) in _flags().items() if byok and not credits]
    assert own_key, "expected at least one model that works only with the customer's own key"
    for model_id in own_key:
        row = page.select_one(f'[data-model-card][data-model-id="{model_id}"]')
        assert row is not None, model_id
        cell = row.select_one('[data-col="providers"]')
        assert cell is not None
        assert cell.get_text(strip=True) == "Own key"
        assert "Your own key" in row.get_text(" ", strip=True)
