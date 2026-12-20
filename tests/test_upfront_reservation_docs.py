"""Agents that get 402 on a low balance need the reservation explained in the docs."""

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.authorize_candidates import HOLD_OUTPUT_TOKENS
from trusted_router.routes.internal import gateway


def test_docs_explain_the_reservation_and_the_402(client: TestClient) -> None:
    response = client.get("/docs")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    heading, = page.select("#billing-usage h3#upfront-reservation")
    section = heading.find_parent("section")
    text = section.get_text(" ", strip=True)
    assert "The hold is not a charge." in text
    assert f"counted up to {HOLD_OUTPUT_TOKENS:,} output tokens" in text
    assert f"Any limit under {HOLD_OUTPUT_TOKENS:,} shrinks the output part of the hold" in text
    # The new subsection must not swallow the sections that follow it.
    assert section["id"] == "billing-usage"
    assert section.select_one("#rate-limit-headers") is None
    assert page.select_one("#rate-limit-headers").find_parent("section", id="billing-usage") is None
    assert "Insufficient credits for this request's upfront reservation of" in text
    for name in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        assert name in text
    toc = page.select_one('nav[aria-label="Table of contents"] ul[aria-label="Billing and limits"]')
    assert toc.select_one('a[href="#upfront-reservation"]').text == "Upfront reservation"


def test_documented_message_matches_the_one_the_router_sends() -> None:
    source = gateway.__file__
    assert source is not None
    with open(source, encoding="utf-8") as handle:
        assert "Insufficient credits for this request's upfront reservation of" in handle.read()


def test_opencode_guide_links_the_explanation(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/docs/opencode").text, "html.parser")
    assert page.select_one('a[href="/docs#upfront-reservation"]')


@pytest.mark.parametrize("path", ["/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"])
def test_agent_indexes_link_the_explanation(client: TestClient, path: str) -> None:
    text = client.get(path).text
    assert "/docs#upfront-reservation" in text
    assert f"plus its output-token limit (up to {HOLD_OUTPUT_TOKENS:,} tokens)" in text
