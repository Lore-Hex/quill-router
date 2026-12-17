import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("url", [
    "/hipaa-llm-api", "/legal/baa", "/legal/hipaa-readiness", "/legal", "/eu", "/docs/evals",
])
def test_healthcare_guidance_recommends_trusted(client: TestClient, url: str) -> None:
    response = client.get(url)
    assert response.status_code == 200
    assert "trustedrouter/trusted" in response.text
    if url in {"/hipaa-llm-api", "/legal/baa", "/legal/hipaa-readiness"}:
        assert "BAA" in response.text and "PHI" in response.text
        assert "trustedrouter/zdr" not in response.text


def test_public_security_explains_custody_limits(client: TestClient) -> None:
    response = client.get("/security")
    assert response.status_code == 200
    assert "gcp-tls-custody" in response.text
    assert "deny-direct-decrypt.json" in response.text
    assert "gcp-tls-cache-cutover.md" in response.text
    assert "Cloud administrators" in response.text
    assert "does not revoke those permissions" in response.text
    assert "A separate browser check is not a receipt" in response.text
