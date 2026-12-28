"""Docs must name the switch that reliably turns reasoning off."""

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient


def test_capabilities_section_says_how_to_turn_reasoning_off(client: TestClient) -> None:
    response = client.get("/docs")
    assert response.status_code == 200
    note, = BeautifulSoup(response.text, "html.parser").select("#model-capabilities #reasoning-off")
    codes = [code.get_text() for code in note.select("code")]
    assert '"reasoning_effort": "none"' in codes
    assert '"reasoning": {"enabled": false}' in codes
    assert "usage.completion_tokens_details.reasoning_tokens" in codes
    text = note.get_text(" ", strip=True)
    assert "some routes ignore it and keep reasoning" in text
    assert "some routes reject it with 400" in text
    assert "its absence alone confirms nothing" in text
