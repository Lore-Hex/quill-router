"""GET /v1/models carries OpenAI's list envelope, not only OpenRouter's.

OpenRouter returns {"data": [...]}. OpenAI returns {"object": "list",
"data": [...]}, and strict OpenAI-compatible model discovery rejects a list
response without `object`. Every variant of the route must carry both keys:
the prebuilt default body, the ?include=endpoints body, and the filtered path
that builds its body per request.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    "query",
    ["", "?include=endpoints", "?supported_parameters=tools"],
    ids=["default", "with-endpoints", "filtered"],
)
def test_models_list_has_openai_list_envelope(client: TestClient, query: str) -> None:
    response = client.get(f"/v1/models{query}")
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert isinstance(body["data"], list) and body["data"]
    assert all(isinstance(row.get("id"), str) for row in body["data"])
