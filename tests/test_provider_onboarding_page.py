from __future__ import annotations

import re

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.provider_contract import (
    PROVIDER_CATALOG_EXAMPLE,
    PROVIDER_CATALOG_SCHEMA_URL,
    PROVIDER_CATALOG_V2_EXAMPLE,
    PROVIDER_CATALOG_V2_SCHEMA_URL,
)


def test_provider_application_collects_complete_integration_and_energy_profile(
    client: TestClient,
) -> None:
    response = client.get("/providers/marketplace")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    template = soup.select_one('[aria-label="Provider onboarding email template"] pre code')
    assert template is not None
    application = template.get_text()
    for field in (
        "Service being offered:",
        "Own inference hardware or reseller:",
        "Downstream inference operators:",
        "Ownership / parent company:",
        "Operational metadata: fields and retention period:",
        "Public ZDR policy URL (required for ZDR):",
        "ZDR scope: models, tiers, regions, account opt-ins, exceptions:",
        "Dynamic placement and cross-region failover:",
        "Region pinning: exact parameter, values, and guarantee:",
        "Actual serving region: response field or header:",
        "Storage, logging, cache, and backup locations:",
        "Attestation verifier, source, releases, and measurements:",
        "Key binding, GPU/downstream coverage, operator access:",
        "Inference powered by 100% renewable energy? Yes / Partly / No / Unknown:",
        "Renewable electricity percentage:",
        "Covered models, regions, facilities, and downstream operators:",
        "Reporting period and measurement method:",
        "Hourly matching or annual matching:",
        "On-site generation, PPAs, RECs / Guarantees of Origin:",
        "Carbon offsets (report separately, not as renewable electricity):",
        "Public evidence URL or independent assurance report:",
        "Exceptions and next review date:",
        "Authentication format and available key scopes (no key):",
        "Pricing page and machine-readable source:",
        "Prompt caching: eligibility, TTL, isolation, and usage fields:",
        "Non-token, batch, priority, and long-context charges:",
        "Billing: prepaid/postpaid, minimum spend, invoice reconciliation:",
        "Production entitlement, test credit, funding and quota requirements:",
        "Error codes, Retry-After, request ID and rate-limit headers:",
        "Redacted provider-checker JSON report and probe date:",
        "Approved public company details and evidence links:",
        "API key: DO NOT INCLUDE",
    ):
        assert field in application, field

    assert "headquarters address is not an inference-location guarantee" in response.text
    evidence = soup.select_one('[aria-labelledby="provider-evidence-heading"]').get_text(" ", strip=True)
    assert "To qualify for ZDR, you must link to a public policy" in evidence
    assert "A private agreement alone is not enough" in evidence
    assert "No training is not the same as zero retention" in response.text
    assert "not the public catalog" in response.text
    assert "Exclude third-party BYOK passthrough" in response.text
    energy = soup.select_one('[aria-labelledby="provider-energy-heading"]')
    assert energy is not None
    assert "failover capacity" in energy.get_text()
    assert "not just your offices" in energy.get_text()
    assert "do not establish 100% renewable electricity" in energy.get_text()
    assert "not independently verified certification" in energy.get_text()


def test_new_providers_can_find_confidential_qualification_and_setup_help(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/providers/marketplace").text, "html.parser")
    assert "Every new provider needs at least one model" in soup.select_one(".lead").get_text()
    guide = soup.select_one("#confidential-onboarding")
    assert guide is not None
    assert guide.select_one('a[data-provider-contact][href="/support?category=provider#support-inquiry"]')
    assert guide.select_one('a[href*="trustedrouter-provider-check"]')
    for term in ("H200", "Intel TDX", "B200", "HGX B300", "Vera Rubin NVL72", "wrong key", "corrupted weights"):
        assert term in guide.get_text()
    assert "NOT TESTED" in guide.select_one("details").get_text()
    assert "Required qualifying model ID" in soup.select_one(".provider-application-template").get_text()


def test_provider_approval_precedes_scoped_pr_and_private_signed_reviews(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/providers/marketplace").text, "html.parser")
    steps = soup.select('[aria-label="Provider onboarding flow"] strong')
    assert [step.get_text(strip=True) for step in steps] == [
        "1. Apply", "2. Meet us", "3. Share a key", "4. Get approval",
    ]
    assert "before approval" in soup.select_one("#credential-handoff").get_text()
    assert soup.select_one('.provider-hero-actions a[href="#after-approval"]')
    section = soup.select_one("#after-approval")
    assert section.select_one('a[href="https://github.com/Lore-Hex/quill-router/fork"]')
    assert section.select_one('a[href$="/.github/PULL_REQUEST_TEMPLATE/new-provider.md"]')
    assert section.select_one('a[href="/docs/receipts#quickstart"]')
    for expected in (
        "your provider only", "automatic catalog and pricing refresh", "fallback off",
        "All required CI checks must pass", "at least two distinct frontier models",
        "every claimed confidential endpoint", "x-inference-receipt", "fresh nonce",
        "original request and response bytes", "private channel", "repeat the endpoint checks",
    ):
        assert expected in section.get_text()
    for link in section.select('a[href^="#"]'):
        assert soup.find(id=link["href"][1:]), link
    submission = section.select_one("#provider-evidence-list").get_text()
    assert "Public ZDR policy URL:" in submission
    for field in ("full commit SHA", "full attestation bundle", "per-endpoint verdicts", "Signed receipt"):
        assert field in submission
    prompt = soup.select_one("#provider-review-prompt").get_text()
    assert "PASS, FAIL or NOT TESTED" in prompt
    assert "Never request secrets" in prompt


def test_provider_onboarding_page_has_machine_readable_requirements(
    client: TestClient,
) -> None:
    response = client.get("/providers/marketplace")

    assert response.status_code == 200
    assert "List your models on TrustedRouter." in response.text
    # Provider operations is reached through the support form: no mailbox, plain
    # or encoded, is published on the page. The only addresses are the site's
    # help and security mailboxes and the example placeholders in the
    # machine-readable requirements.
    addresses = {a.lower() for a in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", response.text)}
    assert addresses
    allowed = {"security@trustedrouter.com"}
    assert all(a in allowed or a.endswith(".example") for a in addresses), addresses
    assert "atob(" not in response.text
    soup = BeautifulSoup(response.text, "html.parser")
    # Every link from the page's own content into the support form asks for
    # provider operations (the shared footer has its own), and a contact link
    # carries nothing but its destination: no attribute a script could decode
    # into an address.
    main = soup.find("main")
    assert main is not None
    support = [a for a in main.select("a[href]") if "support-inquiry" in a["href"]]
    contact = soup.select('a[data-provider-contact]')
    assert len(contact) == 5 and contact == support
    for link in contact:
        assert link["href"] == "/support?category=provider#support-inquiry"
        assert link.get_text(strip=True)
        assert set(link.attrs) <= {"href", "class", "data-provider-contact"}, link.attrs
        assert link["data-provider-contact"] == ""
    assert not soup.select_one('script[src*="provider-marketplace-contact"]')
    # The form is only the first contact: the full application and checker
    # report go in reply to provider operations' email.
    assert "as a reply to that email" in response.text
    assert "email the same address" not in response.text
    assert "Legal company name:" in response.text
    assert "Privacy policy:" in response.text
    assert "DUNS number:" in response.text
    assert "Registered address:" in response.text
    assert "Business phone:" in response.text
    assert "EIN / VAT / corporate tax ID:" in response.text
    assert "Primary contact name:" in response.text
    assert "Primary contact title:" in response.text
    assert "Primary contact email:" in response.text
    assert "Primary contact phone:" in response.text
    assert "Company registration number:" in response.text
    assert "Technical contact name / title / email / phone:" in response.text
    assert "CEO:" in response.text
    assert "Subprocessor list:" in response.text
    assert "Do not email an API key" in response.text
    assert "API key: DO NOT INCLUDE" in response.text
    assert "separate secure handoff" in response.text
    assert "OpenAI-compatible base URL." in response.text
    assert "Canonical catalog." in response.text
    assert "Provider Reliability Contract v2" in response.text
    assert "Copy this output exactly." in response.text
    assert "GET /v1/models" in response.text
    assert "POST /v1/chat/completions" in response.text
    assert "No separate pricing endpoint is required." in response.text
    assert "per_1m_tokens" in response.text
    assert "Do not invent a second format." in response.text
    assert "uvx trustedrouter-provider-check \\" in response.text
    assert "--base-url https://api.provider.com/v1" in response.text
    assert 'href="https://github.com/Lore-Hex/trustedrouter-provider-check"' in response.text
    assert 'href="/docs/provider-conformance"' in response.text
    assert "Featured partnership" in response.text
    assert "Neurometric AI is live on TrustedRouter." in response.text
    assert 'href="/providers/neurometric"' in response.text
    assert "ZDR classification: not contractual" in response.text
    assert client.get("/providers/neurometric").status_code == 200
    assert 'href="/providers/marketplace/catalog.schema.json"' in response.text
    assert 'href="/providers/marketplace/catalog.v2.schema.json"' in response.text
    assert "Always send <code>Retry-After</code>" in response.text
    assert "Document task-specific endpoints." in response.text
    assert "Tell callers exactly what to send." in response.text
    assert "&#34;example_input&#34;" in response.text
    assert "Provider sign in" in response.text
    assert "Exclude account administration, billing, user management" in response.text
    assert (
        '<link rel="canonical" href="https://trustedrouter.com/providers/marketplace">'
        in response.text
    )


def test_provider_onboarding_page_links_the_open_source_checker(
    client: TestClient,
) -> None:
    response = client.get("/providers/marketplace")

    assert response.status_code == 200
    assert "Run the conformance suite before you apply." in response.text
    assert 'href="https://github.com/Lore-Hex/trustedrouter-provider-check"' in response.text
    # Installed from PyPI rather than cloned. A provider who has to clone and
    # build before they can check conformance mostly does not check conformance.
    assert "uvx trustedrouter-provider-check \\" in response.text
    assert "git clone" not in response.text
    assert "TR_PROVIDER_API_KEY" in response.text
    assert "--tier 4" in response.text
    assert "--json provider-report.json" in response.text
    assert "Tiers 1&ndash;4" in response.text
    assert "real, billable completion" in response.text


def test_provider_catalog_schema_is_public_and_matches_documented_example(
    client: TestClient,
) -> None:
    response = client.get("/providers/marketplace/catalog.schema.json")

    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("public")
    assert response.headers["content-type"] == "application/schema+json"
    schema = response.json()
    assert schema["$id"] == PROVIDER_CATALOG_SCHEMA_URL
    assert schema["additionalProperties"] is False
    model_schema = schema["$defs"]["model"]
    assert set(model_schema["required"]) == set(PROVIDER_CATALOG_EXAMPLE["data"][0])
    pricing_schema = model_schema["properties"]["pricing"]
    pricing_example = PROVIDER_CATALOG_EXAMPLE["data"][0]["pricing"]
    assert set(pricing_schema["required"]) == set(pricing_example)
    assert pricing_schema["properties"]["unit"]["const"] == "per_1m_tokens"
    assert isinstance(pricing_example["input"], str)
    assert isinstance(pricing_example["output"], str)
    assert model_schema["properties"]["type"]["const"] == "chat"
    assert "embeddings" not in model_schema["properties"]["endpoints"]["items"]["enum"]
    documentation_schema = model_schema["properties"]["documentation"]
    assert "documentation" not in model_schema["required"]
    assert documentation_schema["additionalProperties"] is False
    assert set(documentation_schema["required"]) == {
        "description",
        "input_format",
        "output_format",
        "example_input",
        "example_output",
    }
    assert documentation_schema["properties"]["example_input"]["maxLength"] == 8192


def test_provider_reliability_contract_v2_is_public_and_complete(
    client: TestClient,
) -> None:
    response = client.get("/providers/marketplace/catalog.v2.schema.json")

    assert response.status_code == 200
    schema = response.json()
    assert schema["$id"] == PROVIDER_CATALOG_V2_SCHEMA_URL
    assert set(schema["required"]) == {
        "object",
        "contract_version",
        "provider",
        "data",
    }
    model_schema = schema["$defs"]["model"]
    assert "reliability" in model_schema["required"]
    assert set(model_schema["properties"]["reliability"]["required"]) == set(
        PROVIDER_CATALOG_V2_EXAMPLE["data"][0]["reliability"]
    )
    provider_schema = schema["properties"]["provider"]
    assert "error_contract" in provider_schema["required"]
    assert (
        provider_schema["properties"]["error_contract"]["properties"]["overload_status"]["const"]
        == 503
    )


def test_provider_onboarding_page_is_discoverable(client: TestClient) -> None:
    providers = client.get("/providers")
    sitemap = client.get("/sitemap-core.xml")
    llms = client.get("/llms.txt")

    assert providers.status_code == sitemap.status_code == llms.status_code == 200
    assert 'href="/providers/marketplace"' in providers.text
    assert "<loc>https://trustedrouter.com/providers/marketplace</loc>" in sitemap.text
    # llms.txt is a markdown navigation index now, so entries are links rather
    # than "Label: url" text.
    assert "[Provider marketplace](https://trustedrouter.com/providers/marketplace)" in llms.text
    assert "https://trustedrouter.com/providers/apply" not in sitemap.text
    assert "https://trustedrouter.com/providers/apply" not in llms.text


def test_provider_onboarding_page_supports_head(client: TestClient) -> None:
    response = client.head("/providers/marketplace")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


def test_legacy_provider_apply_routes_redirect_permanently(client: TestClient) -> None:
    page = client.get("/providers/apply", follow_redirects=False)
    page_with_slash = client.get("/providers/apply/", follow_redirects=False)
    schema = client.get(
        "/providers/apply/catalog.schema.json",
        follow_redirects=False,
    )

    assert page.status_code == 301
    assert page.headers["location"] == "/providers/marketplace"
    assert page_with_slash.status_code == 301
    assert page_with_slash.headers["location"] == "/providers/marketplace"
    assert schema.status_code == 301
    assert schema.headers["location"] == "/providers/marketplace/catalog.schema.json"
