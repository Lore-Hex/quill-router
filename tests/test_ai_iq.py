"""Keep the retired ranking feed off public surfaces."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


def test_external_model_feed_is_retired(client: TestClient) -> None:
    assert client.get("/ai-iq/models.json", follow_redirects=False).status_code == 404


@pytest.mark.parametrize("path", [
    "/choose",
    "/choose/catalog.json",
    "/static/choose-app.html",
    "/static/choose-app.js",
    "/llms.txt",
    "/models",
    "/blog",
    "/docs",
    "/docs/agent-setup",
    "/static/openapi-public.json",
])
def test_no_external_iq_links_or_views(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    text = response.text.lower()
    for retired in ("aiiq.org", "ai iq", "ai_iq", "ai-iq"):
        assert retired not in text
