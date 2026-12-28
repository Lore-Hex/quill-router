import ast

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog import MODELS


def test_bedrock_comparison_and_migration(client: TestClient) -> None:
    page = BeautifulSoup(client.get("/aws-bedrock-alternative").text, "html.parser")
    rows = page.select("section[aria-labelledby=bedrock-choices] table tbody tr")
    assert len(rows) == 5
    assert all(len(row.select("td")) == 5 for row in rows)
    example = page.select_one('[aria-label="AWS Bedrock migration"] pre code').get_text()
    ast.parse(example)
    assert "TRUSTEDROUTER_API_KEY" in example
    assert "inferenceConfig.maxTokens" in page.get_text()


def test_fetch_and_chat_explain_the_other_endpoint(client: TestClient) -> None:
    for src, dest in (("fetch", "deepseek-v4.1-flash"), ("deepseek-v4.1-flash", "fetch")):
        path = f"/models/deepseek/{src}"
        page = BeautifulSoup(client.get(path).text, "html.parser")
        assert page.select_one('link[rel="canonical"]')["href"] == f"https://trustedrouter.com{path}"
        assert page.select_one(f'.md-hero a[href="/models/deepseek/{dest}"]')
        if src == "fetch":
            prompt = page.select_one("#md-agent-prompt").get_text()
            assert "/tools/fetch" in prompt and "Set the model to" not in prompt
        else:
            assert "chat/completions" in page.select_one(".md-hero").get_text()


def test_step_preview_only_hands_off_missing_listing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = "stepfun-ai/step-5-preview"
    live = "stepfun/step-5-preview"
    monkeypatch.delitem(MODELS, old, raising=False)
    for host in ("deepinfra", "fireworks"):
        serve_on_fixture_route(monkeypatch, live, host, author="stepfun")
    for suffix in ("", "/providers", "/pricing"):
        for method in ("GET", "HEAD"):
            response = client.request(method, f"/models/{old}{suffix}?a=x%20y&a=2", follow_redirects=False)
            assert response.status_code == 302
            assert response.headers["location"] == f"/models/{live}{suffix}?a=x%20y&a=2"
            assert client.get(response.headers["location"], follow_redirects=False).status_code == 200
    assert client.get(f"/models/{old}/unknown", follow_redirects=False).status_code == 404
    serve_on_fixture_route(monkeypatch, old, "fireworks", author="stepfun")
    assert client.get(f"/models/{old}", follow_redirects=False).status_code == 200


def test_step_preview_missing_both_does_not_redirect(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    for publisher in ("stepfun-ai", "stepfun"):
        monkeypatch.delitem(MODELS, f"{publisher}/step-5-preview", raising=False)
    assert client.get("/models/stepfun-ai/step-5-preview", follow_redirects=False).status_code == 404
