"""Strict post-quantum transport must be findable from the docs and the llms files."""

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

GUIDE = "https://trust.trustedrouter.com/strict-pq.html"


def test_docs_summarise_strict_mode_with_its_limits(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/docs").text, "html.parser")
    section, = page.select("section#post-quantum")
    assert section.select_one(f'a[href="{GUIDE}"]')
    codes = {code.get_text() for code in section.select("code")}
    assert {"X25519MLKEM768", "tr-pq-http11-v1", "/v1/pq/", "Idempotency-Key", "provider.only"} <= codes
    text = section.get_text(" ", strip=True)
    assert "a transport policy, not another privacy level" in text
    assert "The gateway and the chosen provider still read the request" in text
    assert "There is no fallback to an ordinary connection" in text
    assert "OpenSSL 3.5 or later" in text
    toc = page.select_one('nav[aria-label="Table of contents"] ul[aria-label="Privacy"]')
    assert toc.select_one('a[href="#post-quantum"]').text == "Post-quantum transport"


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_link_the_strict_guide(client: TestClient, path: str) -> None:
    text = client.get(path).text
    line, = [row for row in text.splitlines() if row.startswith("- Post-quantum transport:")]
    assert "X25519MLKEM768" in line and "tr-pq-http11-v1" in line
    assert "not a privacy level" in line
    assert "https://trustedrouter.com/docs#post-quantum" in line
    assert GUIDE in line
