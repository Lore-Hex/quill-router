import ast

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import (
    PRIVACY_TIER_CONFIDENTIAL,
    endpoint_meets_privacy_requirement,
    endpoints_for_model,
)


def test_confidential_example_has_an_eligible_catalog_route(client: TestClient) -> None:
    response = client.get("/deepseek-api-privacy")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    code = next(block.get_text() for block in soup.select("pre code") if "from openai import OpenAI" in block.get_text())
    call = next(
        node for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "create"
    )
    arguments = {keyword.arg: ast.literal_eval(keyword.value) for keyword in call.keywords}
    assert arguments["extra_body"]["provider"]["min_privacy"] == "confidential"
    assert any(
        endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
        for endpoint in endpoints_for_model(arguments["model"])
    ), "The documented Confidential example must have an eligible route in the catalog"
