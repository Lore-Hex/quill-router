"""Docs must say how to check a key, because the public catalog accepts any key."""

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient


def test_api_reference_explains_how_to_check_a_key(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/docs").text, "html.parser")
    note, = page.select("#authentication #check-a-key")
    text = note.get_text(" ", strip=True)
    assert text.startswith("To check that a key works, call GET /v1/key")
    assert "On the inference host, other read endpoints" in text
    assert "the catalog is public and returns 200 whatever key you send" in text
    for endpoint in ("GET /v1/models/{id}", "/v1/models/count", "/v1/endpoints", "/v1/providers"):
        assert endpoint in text
    assert "Invalid API key" in text


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_explain_how_to_check_a_key(client: TestClient, path: str) -> None:
    text = client.get(path).text
    assert "Check a key: GET /v1/key returns 200 with the key's details, or 401" in text
    assert "Do not validate a key with GET /v1/models" in text
    assert "On api.trustedrouter.com, GET /v1/models/{id}" in text


def test_public_catalog_really_ignores_the_key(client: TestClient) -> None:
    response = client.get("/v1/models", headers={"Authorization": "Bearer sk-tr-not-a-real-key"})
    assert response.status_code == 200
    assert client.get("/v1/key", headers={"Authorization": "Bearer sk-tr-not-a-real-key"}).status_code == 401
    assert client.get("/v1/key").status_code == 401
