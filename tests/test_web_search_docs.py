from __future__ import annotations

import json

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient


def test_web_search_docs_publish_contract_and_privacy_boundary(client: TestClient) -> None:
    response = client.get("/docs/web-search")

    assert response.status_code == 200
    assert '"type": "web_search"' in response.text
    assert "response.web_search_call.completed" in response.text
    assert "web_search_call.action.sources" in response.text
    assert "Exa receives those queries" in response.text
    assert "trustedrouter/zdr" in response.text
    assert "trustedrouter/e2e" in response.text
    assert "/v1/chat/completions" in response.text
    assert "openrouter:web_search" in response.text
    assert '"max_tool_calls": 1' in response.text
    assert "not implemented and return explicit errors" in response.text
    assert '"engine": "context.dev"' in response.text
    assert '"engine": "context"' not in response.text
    assert "$0.006 per provider credit" in response.text
    assert "not the provider's actual dollar cost" in response.text
    assert "unused reservation is released" in response.text
    assert "conservative_credit_tariff" in response.text
    assert "retention and use for model training" in response.text


def test_web_search_docs_are_discoverable(client: TestClient) -> None:
    assert 'href="/docs/web-search"' in client.get("/docs").text
    assert "/docs/web-search" in client.get("/docs/llms.txt").text
    assert "/docs/web-search" in client.get("/docs/llms-full.txt").text
    assert (
        "<loc>https://trustedrouter.com/docs/web-search</loc>"
        in client.get("/sitemap-core.xml").text
    )


def test_nimble_search_is_opt_in_and_disclosed(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/docs/web-search").text, "html.parser")
    section = page.select_one("h2#nimble").find_parent("section")
    assert section["id"] == "nimbleway"  # Existing deep links.
    assert "Nimbleway" not in page.get_text()
    assert json.loads(section.select_one("pre code").get_text()) == {
        "type": "web_search",
        "engine": "nimble",
    }
    assert "$0.001161" in section.get_text()
    assert "https://api.trustedrouter.com/v1" in section.get_text()
    assert "without switching engines" in section.get_text()
    for path in ("/docs", "/docs/llms.txt", "/docs/llms-full.txt"):
        listing = client.get(path).text
        assert "/docs/web-search#nimble" in listing
        assert "/docs/web-search#nimbleway" not in listing
        assert "Nimble Search Lite" in listing
        assert "WebRouter by Nimble" in listing
        assert "Nimbleway" not in listing
    vendors = client.get("/legal/subprocessors.json").json()["system_subprocessors"]
    nimble = next(item for item in vendors if item["name"] == "Nimble")
    assert "model-generated search query" in nimble["data_access"]
    assert "does not claim ZDR" in nimble["data_access"]
    assert nimble["policy_url"] == "https://www.nimbleway.com/privacy-policy"


def test_claude_search_states_its_price_and_limits(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/docs/web-search").text, "html.parser")
    section = page.select_one("h2#claude").find_parent("section")
    assert json.loads(section.select_one("pre code").get_text()) == {
        "type": "web_search_20250305",
        "name": "web_search",
        "max_uses": 3,
    }
    text = section.get_text(" ", strip=True)
    assert "POST https://api.trustedrouter.com/v1/messages , on the Google Cloud gateway" in text
    assert "1 to 10 and is 5 if you leave it out" in text
    assert "Each successful search costs $0.01055" in text
    assert "A failed search has no search fee" in text
    assert "We hold the cost of that many searches when the request starts" in text
    assert "usage.server_tool_use.web_search_requests counts them" in text
    assert "plus model usage. The pages Claude reads count as input tokens" in text
    assert "Disconnecting does not cancel the charge" in text
    assert "you pay if the answer finishes. If the answer fails or times out, the charge is refunded" in text
    assert "not streamed if it is ready within 10 minutes, even if you have disconnected" in text
    assert "with Claude models that Anthropic or Azure serves" in text
    assert "Bedrock or Google Vertex AI and requests for zero data retention (ZDR) are refused" in text
    assert "pause_turn" in text
    assert "from web_search_20260209 on, return a 400 error" in text
    whole = page.get_text(" ", strip=True)
    assert "Claude's own web search takes the settings of Anthropic's tool instead" in whole
    assert "None of these engines receives the original request body" in whole
    assert "Anthropic or Azure, receives your conversation and tool settings" in whole
    assert "Claude's own web search is refused there too" in whole


def test_webrouter_is_distinct_from_direct_nimble_search(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/docs/web-search").text, "html.parser")
    section = page.select_one("h2#webrouter").find_parent("section")
    assert json.loads(section.select_one("pre code").get_text()) == {
        "type": "web_search",
        "engine": "webrouter",
    }
    assert "$0 per search" in section.get_text()
    assert "$0.001161" not in section.get_text()
    assert "zero data retention (ZDR) for WebRouter" in section.get_text()
    assert "downstream search providers and retries" in section.get_text()
    assert "provider.zdr" in section.get_text()
    assert "uses its own credentials" in section.get_text()
    assert "web_search_providers" in section.get_text()
    assert "nimble_selection" in section.get_text()
    assert section.select_one('a[href="#nimble"]')
    for path in ("/docs", "/docs/llms.txt", "/docs/llms-full.txt"):
        assert "/docs/web-search#webrouter" in client.get(path).text
    vendors = client.get("/legal/subprocessors.json").json()["system_subprocessors"]
    nimble = next(item for item in vendors if item["name"] == "Nimble")
    assert "WebRouter" in nimble["purpose"]
    assert "zero data retention (ZDR) for WebRouter" in nimble["data_access"]
    assert "downstream search providers" in nimble["data_access"]


def test_context_dev_docs_have_a_direct_link_and_canonical_engine(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/docs/web-search").text, "html.parser")
    headings = soup.select("h2#context-dev")
    assert len(headings) == 1
    heading = headings[0]
    assert heading.get_text() == "Choose context.dev"
    assert "scroll-margin-top:16px" in heading.get("style", "")
    section = heading.find_parent("section")
    example = json.loads(section.select_one("pre code").get_text())
    assert example["engine"] == "context.dev"
    assert "context is not accepted" in section.get_text(" ", strip=True)
    for endpoint in (
        "https://api.trustedrouter.com/v1",
        "https://api-aws.trustedrouter.com/v1",
        "https://api-azure.trustedrouter.com/v1",
    ):
        assert endpoint in section.get_text()
    assert "Other gateways return an unavailable error" not in section.get_text()
    for path in ("/docs", "/docs/llms.txt", "/docs/llms-full.txt"):
        assert "/docs/web-search#context-dev" in client.get(path).text


def test_exa_is_disclosed_as_a_system_subprocessor(client: TestClient) -> None:
    response = client.get("/legal/subprocessors.json")

    assert response.status_code == 200
    exa = next(item for item in response.json()["system_subprocessors"] if item["name"] == "Exa")
    assert "model-generated search query" in exa["data_access"]
    assert "blocked on ZDR, E2E/confidential, and EU" in exa["data_access"]
    assert exa["policy_url"] == "https://exa.ai/privacy"


def test_context_is_disclosed_without_claiming_zdr(client: TestClient) -> None:
    response = client.get("/legal/subprocessors.json")
    assert response.status_code == 200
    context = next(item for item in response.json()["system_subprocessors"] if item["name"] == "context.dev")
    assert "explicitly select" in context["purpose"]
    assert "model-generated search query" in context["data_access"]
    assert "retention and use for model training" in context["data_access"]
    assert "does not claim ZDR" in context["data_access"]
    assert "blocked on ZDR, E2E/confidential, and EU" in context["data_access"]
    assert context["policy_url"] == "https://www.context.dev/privacy"
