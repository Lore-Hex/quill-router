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
    panel = note.find_parent(class_="panel")
    body = re.search(r"-d '(\{.*\})'", panel.select_one("pre").get_text(), re.S)
    assert body
    request = json.loads(body.group(1))
    assert request["model"].startswith("trustedrouter/")
    assert request["max_tokens"] >= 256
    text = note.get_text(" ", strip=True)
    assert 'finish_reason: "length"' in text
    assert "You pay for the tokens used, not the limit." in text
