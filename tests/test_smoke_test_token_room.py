"""The agent-setup smoke test must leave room for a reasoning model to answer."""

import json
import re

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient


def test_smoke_test_leaves_room_and_says_why(client: TestClient) -> None:
    response = client.get("/docs/agent-setup")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    note, = page.select("#smoke-test-tokens")
    body = re.search(r"-d '(\{.*\})'", note.find_previous("pre").get_text(), re.S)
    assert body
    request = json.loads(body.group(1))
    assert request["model"].startswith("trustedrouter/")
    assert request["max_tokens"] >= 512
    text = note.get_text(" ", strip=True)
    assert 'finish_reason: "length"' in text
    assert "not the limit" in text
