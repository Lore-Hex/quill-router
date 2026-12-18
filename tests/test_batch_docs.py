from fastapi.testclient import TestClient


def test_batch_docs_publish_drop_in_contract(client: TestClient) -> None:
    response = client.get("/docs/batch")

    assert response.status_code == 200
    assert "OpenRouter-Compatible Batch API Quickstart" in response.text
    assert '<link rel="canonical" href="https://trustedrouter.com/docs/batch">' in response.text
    assert "This model is only available through the Batch API." in response.text
    assert "Does TrustedRouter support the OpenRouter Batch API?" in response.text
    assert "POST /api/beta/batches" in response.text
    assert "GET /api/beta/batches/{id}" in response.text
    assert "/v1/chat/completions" in response.text
    assert "/v1/responses" in response.text
    assert "/v1/messages" in response.text
    assert "/v1/embeddings" in response.text
    assert "Keep endpoint and model before requests" in response.text
    assert '"max_tokens": 64' in response.text
    assert "Use the provider's real Batch API" in response.text
    assert "published 50% discount" in response.text
    assert "50,000 requests per batch" in response.text


def test_batch_docs_disclose_encrypted_retention_boundary(client: TestClient) -> None:
    response = client.get("/docs/batch")

    assert "opts into temporary encrypted storage" in response.text
    assert "automatically deleted after 30 days" in response.text
    assert "Strict EU data-residency batch execution is not included" in response.text
    assert "do not receive plaintext batch content" in response.text
    assert "depends on GCP KMS, Cloud Storage, and the project's IAM administration" in (
        response.text
    )
    assert "not the same zero-retention property" in response.text
    assert "provider receives and temporarily retains plaintext input for up to 26 hours" in (
        response.text
    )
    assert "provider results for up to 6 hours" in response.text
    assert "never used for privacy-constrained aliases" in response.text


def test_batch_docs_are_discoverable(client: TestClient) -> None:
    assert 'href="/docs/batch"' in client.get("/docs").text
    assert 'href="/docs/batch"' in client.get("/security").text
    assert "/docs/batch" in client.get("/llms.txt").text
    assert "/docs/batch" in client.get("/docs/llms.txt").text
    assert "/docs/batch" in client.get("/docs/llms-full.txt").text
    assert "<loc>https://trustedrouter.com/docs/batch</loc>" in client.get("/sitemap-core.xml").text


def test_public_privacy_and_legal_pages_scope_batch_retention(client: TestClient) -> None:
    security = client.get("/security")
    assert security.status_code == 200
    assert "Ordinary synchronous and streaming inference does not retain it" in (security.text)
    assert "opt-in Batch API" in security.text
    assert "temporarily retains enclave-encrypted artifacts for up to 30 days" in security.text
    assert "Batch requests use temporary encrypted storage" in security.text

    privacy = client.get("/privacy")
    assert privacy.status_code == 200
    assert "Submitting a Batch request is an explicit instruction" in privacy.text
    assert "scheduled for deletion after 30 days" in privacy.text

    legal = client.get("/legal")
    assert "not covered by the default zero-retention posture" in legal.text
    assert "approved its encrypted 30-day retention boundary in writing" in legal.text

    dpa = client.get("/legal/dpa")
    assert "Batch instruction" in dpa.text
    assert "excluded from the default zero-retention commitment" in dpa.text
    assert "plaintext input for up to 26 hours" in dpa.text
    assert "provider results for up to 6 hours" in dpa.text
    assert "blocked for ZDR, E2E/confidential, regional, and BYOK routes" in dpa.text

    subprocessors = client.get("/legal/subprocessors")
    assert "provider-native Batch may temporarily retain plaintext input" in subprocessors.text
    assert "provider results for up to 6 hours" in subprocessors.text

    baa = client.get("/legal/baa")
    assert "signed BAA amendment" in baa.text
    assert "do not use Batch unless a signed amendment expressly permits it" in baa.text
