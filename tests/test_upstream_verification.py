from __future__ import annotations

from fastapi.testclient import TestClient

from trusted_router.catalog_data import PROVIDERS
from trusted_router.upstream_verification import (
    GATEWAY_COMMIT,
    NOT_UPSTREAM_PROVIDERS,
    UPSTREAM_VERIFICATIONS,
    by_provider,
    upstream_verification_payload,
)


def test_every_confidential_catalog_provider_is_described() -> None:
    confidential = {
        key for key, provider in PROVIDERS.items() if provider.provider_confidential_compute
    }
    described = set(by_provider())
    assert confidential - NOT_UPSTREAM_PROVIDERS <= described
    assert described <= set(PROVIDERS)


def test_rows_never_overclaim() -> None:
    assert len(by_provider()) == len(UPSTREAM_VERIFICATIONS)
    for row in UPSTREAM_VERIFICATIONS:
        assert row.gaps, row.provider
        if row.signed_verdict:
            assert row.policy, row.provider
        else:
            assert row.policy is None, row.provider
        if not row.verified:
            assert not row.fails_closed and not row.signed_verdict, row.provider
        for source in row.sources:
            assert GATEWAY_COMMIT in source.url


def test_only_receipt_backed_providers_name_a_policy() -> None:
    signed = {row.provider for row in UPSTREAM_VERIFICATIONS if row.signed_verdict}
    assert signed == {"tinfoil", "chutes"}


def test_trust_providers_page_and_json(client: TestClient) -> None:
    page = client.get("/trust/providers")
    assert page.status_code == 200
    for row in UPSTREAM_VERIFICATIONS:
        assert row.name in page.text
    assert "tinfoil-snp-dual-source-v1" in page.text
    payload = client.get("/trust/providers.json")
    assert payload.status_code == 200
    assert payload.json() == upstream_verification_payload()
    assert {p["provider"] for p in payload.json()["providers"]} == set(by_provider())
    assert '/trust/providers"' in client.get("/badge").text
