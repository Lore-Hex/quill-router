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
    assert "Private keys are encrypted at rest" in response.text
    assert "explicitly approved, attested gateway images" in response.text
    assert "Cloud administrators cannot directly decrypt the keys under the current policy" in response.text
    assert "Administrators who control that policy remain part of the trust model" in response.text
    assert 'href="https://trust.trustedrouter.com/">verify the running gateway' in response.text
    assert "Choose Confidential or Trusted routes" in response.text
    assert "There is no fallback to an unverified gateway" in response.text
