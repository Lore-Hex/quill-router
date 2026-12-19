"""Sandboxed agents need the hosts to allowlist named where they read first."""

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient


@pytest.mark.parametrize("path", ["/docs", "/docs/spend-controls"])
def test_api_hosts_section_names_the_hosts_to_allow(client: TestClient, path: str) -> None:
    page = BeautifulSoup(client.get(path).text, "html.parser")
    note, = page.select("#two-hosts #egress-allowlist")
    assert [code.get_text() for code in note.select("code")] == [
        "api.trustedrouter.com",
        "trustedrouter.com",
        "llms.txt",
    ]
    text = note.get_text(" ", strip=True)
    assert "That is all an inference-only agent needs" in text
    assert "allow that hostname in place of the default" in text
    assert "not as a TrustedRouter JSON error" in text


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_name_the_hosts_to_allow(client: TestClient, path: str) -> None:
    text = client.get(path).text
    assert "allow api.trustedrouter.com:443 for inference, or the regional" in text
    assert "trustedrouter.com:443 is needed only to read docs and llms.txt or to manage keys" in text
