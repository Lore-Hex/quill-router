"""API reference notes: how to check a key, and how to frame request bodies."""

from html.parser import HTMLParser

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


class _TagBalance(HTMLParser):
    """Fail on a closing tag that does not match the innermost open tracked tag."""

    TRACKED = {"section", "div", "p", "ul", "li", "code", "h2", "h3"}

    def __init__(self) -> None:
        super().__init__()
        self.open: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.TRACKED:
            self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.TRACKED:
            assert self.open and self.open[-1] == tag, f"</{tag}> at {self.getpos()} closes {self.open[-3:]}"
            self.open.pop()


def test_api_reference_explains_content_length_bodies(client: TestClient) -> None:
    html = client.get("/docs").text
    page = BeautifulSoup(html, "html.parser")
    note, = page.select("#authentication > p#content-length-bodies")
    text = note.get_text(" ", strip=True)
    assert "does not accept Transfer-Encoding: chunked request bodies on any route" in text
    assert "400 with the code unsupported_transfer_encoding" in text
    assert "the message use a Content-Length request body" in text
    assert "Buffer the full body there" in text
    assert "Streaming responses are not affected" in text
    balance = _TagBalance()
    balance.feed(html)
    assert balance.open == []


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_explain_content_length_bodies(client: TestClient, path: str) -> None:
    text = client.get(path).text
    assert "rejects Transfer-Encoding: chunked request bodies with 400 unsupported_transfer_encoding" in text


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
