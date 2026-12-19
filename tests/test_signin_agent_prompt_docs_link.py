"""The agent prompt on /sign-in-with-trustedrouter must link docs that load without a key.

The API host answers every /docs path with 401 "Invalid API key", so an agent
following a docs link there gets an auth error instead of the reference.
"""

from pathlib import Path

from fastapi.testclient import TestClient

TEMPLATES = Path(__file__).parents[1] / "src/trusted_router/templates/public"


def test_agent_prompt_links_the_website_reference(client: TestClient) -> None:
    page = client.get("/sign-in-with-trustedrouter").text
    assert "Full API reference: https://trustedrouter.com/docs/llms-full.txt" in page
    assert client.get("/docs/llms-full.txt").status_code == 200


def test_no_public_template_links_docs_on_the_api_host() -> None:
    templates = sorted(TEMPLATES.rglob("*.html"))
    assert templates
    offenders = [
        path.name
        for path in templates
        if "api.trustedrouter.com/docs" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
