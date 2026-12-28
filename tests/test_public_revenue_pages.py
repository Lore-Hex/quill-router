from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.lifecycle_clock import catalog_predates
from trusted_router.catalog import META_MODEL_IDS, MODELS, endpoints_for_model
from trusted_router.catalog_data import Model
from trusted_router.config import Settings
from trusted_router.dashboard import PUBLIC_PAGES
from trusted_router.homepage import public_catalog_claim
from trusted_router.pricing import (
    SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS,
    STANDARD_PRICE_MARKUP_BASIS_POINTS,
)
from trusted_router.provider_lifecycle import (
    XIAOMI_MIMO_V25_PRO_ULTRASPEED_RETIREMENT_AT,
)

# Public pages that sell, compare or explain the product. Each must render as
# its own page: a template breakage or a route that falls through to another
# page is caught by the structure below, not by a pinned headline.
REVENUE_PAGES = (
    "/compare/openrouter",
    "/compare/vercel-ai-gateway",
    "/compare/litellm",
    "/docs/migrate-from-openrouter",
    "/docs/synth",
    "/docs/receipts",
    "/synth",
    "/resources",
    "/customers/robot-robot-human",
    "/careers",
    "/blog",
    "/blog/they-are-still-training-on-your-data",
    "/blog/no-log-is-a-promise-attestation-is-proof",
    "/blog/fusion-evals-open-source",
    "/blog/sign-in-with-trustedrouter",
    "/sign-in-with-trustedrouter",
    "/security",
    "/eu",
    # SEO landing pages, each targeting a high-intent buyer query.
    "/openrouter-alternative",
    "/private-llm-api",
    "/hipaa-llm-api",
    "/llm-zero-data-retention",
    "/claude-api-privacy",
    "/litellm-alternative",
    "/portkey-alternative",
    "/confidential-computing-llm",
    "/badge",
    "/tinfoil-alternative",
    "/openai-compatible-llm-api",
    "/kimi-k2-api",
    "/gemini-flash-alternative",
    "/llm-provider-latency-benchmarks",
    "/azure-openai-alternative",
    "/deepseek-api-privacy",
    "/glm-5-api",
    "/gdpr-compliant-llm-api",
    "/chinese-ai-models-us-hosted",
    "/minimax-m3-api",
    "/best-llm-router",
    "/new-york-token-exchange",
    "/llm-failover",
    "/groq-alternative",
    "/vertex-ai-alternative",
    "/llm-api-for-financial-services",
    "/llm-api-for-law-firms",
    "/llm-data-residency",
    "/no-log-llm-api",
    "/anonymous-llm-api",
    "/cline-api-provider",
    "/sillytavern-api",
    "/aws-bedrock-alternative",
    "/llm-document-processing",
    "/gpt-oss-120b-api",
    "/eu-ai-act-llm-compliance",
    "/x402-llm-api",
)


def test_revenue_pages_are_public(client: TestClient) -> None:
    headings: dict[str, str] = {}
    for path in REVENUE_PAGES:
        response = client.get(path)
        assert response.status_code == 200, f"{path} returned {response.status_code}"
        page = BeautifulSoup(response.text, "html.parser")
        # The page is the one asked for: its canonical and og:url name this
        # path, and it has its own title and headline.
        canonical = page.select_one('link[rel="canonical"]')
        assert canonical is not None and urlsplit(canonical["href"]).path == path, path
        og_url = page.select_one('meta[property="og:url"]')
        assert og_url is not None and urlsplit(og_url["content"]).path == path, path
        assert page.title is not None and page.title.get_text(strip=True), path
        heading = page.select_one("main h1")
        assert heading is not None and heading.get_text(strip=True), f"{path} has no headline"
        headings[path] = heading.get_text(" ", strip=True)
        # Every public page must unfurl: og:title + a card image.
        for selector in ('meta[property="og:title"]', 'meta[property="og:image"]', 'meta[name="twitter:card"]'):
            meta = page.select_one(selector)
            assert meta is not None and meta.get("content"), f"{path} missing {selector}"
        # A visitor can sign up from every page, and the wallet sign-in that
        # needs no OAuth configuration is always offered.
        assert page.select_one('[data-action="open-signin"]'), path
        assert page.select_one('#signinModal [data-action="metamask-signin"]'), path
        # No placeholder copy and no error page rendered as content.
        assert "Approved short copy only" not in response.text
        assert "Invalid API key" not in response.text
    # No two routes render the same page.
    duplicated = {heading for heading in headings.values() if list(headings.values()).count(heading) > 1}
    assert not duplicated, {path: heading for path, heading in headings.items() if heading in duplicated}
    # The editorial OpenRouter guide keeps its own article layout.
    article = BeautifulSoup(client.get("/openrouter-alternative").text, "html.parser")
    assert "openrouter-article" in article.body.get("class", [])


def test_receipts_page_states_the_fees_billing_charges(client: TestClient) -> None:
    # The page's fee claims must be the rates the billing code applies: every
    # percentage it states is one of them, and it states both.
    text = BeautifulSoup(client.get("/docs/receipts").text, "html.parser").get_text(" ", strip=True)
    billed = {
        f"{basis_points / 100:g}%"
        for basis_points in (SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS, STANDARD_PRICE_MARKUP_BASIS_POINTS)
    }
    stated = re.findall(r"\d+(?:\.\d+)?\s?%", text)
    assert {percentage.replace(" ", "") for percentage in stated} == billed, stated


def test_rrh_customer_story_scopes_privacy_claims_and_uses_tailored_og(
    client: TestClient,
) -> None:
    response = client.get("/customers/robot-robot-human")

    assert response.status_code == 200
    assert (
        "Gateway attestation and provider guarantees answer different questions." in response.text
    )
    assert "TrustedRouter did not inspect prompt or output content." in response.text
    assert "independently verified E2E routes" in response.text
    assert "not a single page ever leaving" not in response.text.lower()
    card = "https://trustedrouter.com/static/og/rrh-case-study.png"
    assert f'property="og:image" content="{card}"' in response.text
    assert f'name="twitter:image" content="{card}"' in response.text
    assert client.get("/static/og/rrh-case-study.png").status_code == 200


def test_public_pages_never_weaken_content_handling_to_a_default(
    client: TestClient,
) -> None:
    paths = tuple(
        sorted(
            {
                "/",
                "/privacy",
                "/legal",
                "/legal/dpa",
                "/legal/baa",
                *(f"/{key}" for key in PUBLIC_PAGES),
            }
        )
    )
    weak_claims = (
        "prompt logs by default",
        "prompt storage by default",
        "prompt or output content by default",
        "prompt or output storage by default",
        "prompts by default",
        "nothing stored by default",
        "nothing kept by default",
        "content storage is opt-in",
    )

    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, f"{path} returned {response.status_code}"
        rendered = response.text.lower()
        for claim in weak_claims:
            assert claim not in rendered, f"{path} contains weak claim {claim!r}"


def test_signup_grant_amount_is_not_advertised(client: TestClient) -> None:
    for path in [
        "/",
        "/pricing",
        "/sign-in-with-trustedrouter",
        "/blog/sign-in-with-trustedrouter",
    ]:
        response = client.get(path)
        assert response.status_code == 200, f"{path} returned {response.status_code}"
        # The homepage's skyline test puts model prices such as $0.10 in the page as data.
        rendered = re.sub(r'<script id="skyline-data".*?</script>', "", response.text, flags=re.DOTALL).lower()
        # The grant amounts, not a listed model price such as $0.1055/1m.
        assert not re.search(r"\$0\.[13]0(?![0-9])", rendered), path
        assert "ten cents" not in rendered

    for path in [
        Path("docs/sign-in-with-trustedrouter.md"),
        Path("src/trusted_router/templates/console/welcome.html"),
    ]:
        source = path.read_text().lower()
        assert "$0.10" not in source
        assert "$0.30" not in source
        assert "ten cents" not in source


def test_creator_cashout_copy_is_processor_neutral(client: TestClient) -> None:
    for path in ("/sign-in-with-trustedrouter",):
        response = client.get(path)
        assert response.status_code == 200, f"{path} returned {response.status_code}"
        assert "$100" in response.text
        assert "Routable" not in response.text

    for path in (
        Path("docs/sign-in-with-trustedrouter.md"),
    ):
        source = path.read_text(encoding="utf-8")
        assert "$100" in source
        assert "Routable" not in source


def test_revenue_pages_support_link_checkers(client: TestClient) -> None:
    paths = [
        "/compare/openrouter",
        "/compare/vercel-ai-gateway",
        "/compare/litellm",
        "/docs/migrate-from-openrouter",
        "/docs/synth",
        "/synth",
        "/blog",
        "/blog/they-are-still-training-on-your-data",
        "/blog/no-log-is-a-promise-attestation-is-proof",
        "/blog/fusion-evals-open-source",
        "/security",
        "/badge",
        "/eu",
        "/models",
    ]

    for path in paths:
        assert client.head(path).status_code == 200
        slash_response = client.get(f"{path}/", follow_redirects=False)
        assert slash_response.status_code == 200


def test_confidential_ai_badge_is_embeddable_and_scoped(client: TestClient) -> None:
    response = client.get("/badge")
    assert response.status_code == 200
    assert "Confidential AI" in response.text
    assert 'model="trustedrouter/confidential"' in response.text
    assert 'provider.min_privacy="confidential"' in response.text
    assert "explicit ZDR on the same route" in response.text
    assert "not a SOC 2, ISO 27001, HIPAA, or product-wide certification" in response.text
    assert "https://trustedrouter.com/static/badges/confidential-ai-light.svg" in response.text
    assert "https://trustedrouter.com/static/badges/confidential-ai-dark.svg" in response.text
    assert "certified confidential" not in response.text.casefold()
    card = "https://trustedrouter.com/static/og/confidential-ai-badge.png"
    assert f'property="og:image" content="{card}"' in response.text
    assert f'name="twitter:image" content="{card}"' in response.text
    assert "TrustedRouter Confidential AI trust seal with hardware attestation" in response.text
    assert client.get("/static/og/confidential-ai-badge.png").status_code == 200

    for asset in (
        "/static/badges/confidential-ai-light.svg",
        "/static/badges/confidential-ai-dark.svg",
        "/static/badges/confidential-ai-seal.svg",
        "/static/badges/confidential-ai-light.png",
        "/static/badges/confidential-ai-dark.png",
        "/static/badges/confidential-ai-seal.png",
    ):
        badge = client.get(asset)
        assert badge.status_code == 200, asset
        assert "public" in badge.headers["cache-control"]


def test_confidential_cowork_moves_to_nyte(client: TestClient) -> None:
    for path in ("/confidential-cowork", "/confidential-cowork/"):
        for method in ("GET", "HEAD"):
            response = client.request(method, path, follow_redirects=False)
            assert response.status_code == 301
            assert response.headers["location"] == "https://nytokenexchange.com/trusted-cowork"
    screenshot = client.get("/static/trusted-cowork-icon.png")
    assert screenshot.status_code == 200
    assert screenshot.headers["content-type"] == "image/png"

    canonical_mark = 'd="M1.4 7.5H6.5L11 12M1.4 16.5H4L8.5 12M1.4 12H15.5"'
    for asset in (
        "/static/badges/confidential-ai-light.svg",
        "/static/badges/confidential-ai-dark.svg",
        "/static/badges/confidential-ai-seal.svg",
    ):
        assert canonical_mark in client.get(asset).text

    homepage = client.get("/")
    assert 'href="/badge">Confidential AI badge</a>' in homepage.text

    security = client.get("/security")
    assert 'href="/badge">Get the badge</a>' in security.text
    assert "Chutes requests are encrypted to the measured GPU workload" in security.text
    assert "nras.attestation.nvidia.com" in security.text
    assert "api.trustedservices.intel.com" in security.text
    assert "never falls back to plaintext Chutes transport" in security.text


def test_blog_has_no_phd_hiring_banner(client: TestClient) -> None:
    for path in [
        "/blog",
        "/blog/they-are-still-training-on-your-data",
        "/blog/no-log-is-a-promise-attestation-is-proof",
        "/blog/sign-in-with-trustedrouter",
    ]:
        response = client.get(path)
        assert response.status_code == 200
        assert "hiring-banner" not in response.text
        assert "PhD researchers" not in response.text
        assert "We're hiring" not in response.text


def test_public_pricing_matches_five_point_five_percent_billing_policy(
    client: TestClient,
) -> None:
    pricing = client.get("/pricing")
    assert pricing.status_code == 200
    assert 'data-signin-mode="signup">Get an API key</button>' in pricing.text
    assert "provider cost + 5.5%" in pricing.text
    assert "direct provider quote + 20%" in pricing.text
    assert "Cheaper. Smarter. More reliable. More secure." in pricing.text
    assert "5.5% pay as you go fee on credit purchases" in pricing.text
    assert 'href="https://openrouter.ai/pricing"' in pricing.text
    assert "provider-specific prices are listed on the Models page" in pricing.text
    assert '<a class="btn secondary" href="/models">Browse model prices</a>' in pricing.text
    assert "10% markup" not in pricing.text

    comparison = client.get("/compare/openrouter")
    assert comparison.status_code == 200
    assert "5.5% on prepaid model cost" in comparison.text
    # The fee bases differ and the page now says so: OpenRouter's 5.5%
    # ($0.80 min) applies when buying credits with inference at list price;
    # ours applies to prepaid model cost.
    assert "5.5% ($0.80 min) buying credits; inference at list price" in comparison.text
    assert "Provider cost + 5.5% markup" in comparison.text
    assert "10% markup" not in comparison.text

    llms = client.get("/llms.txt")
    assert llms.status_code == 200
    assert "Text and embedding prepaid pricing is provider cost + 5.5%" in llms.text
    assert "Video generation is the direct provider quote + 20%" in llms.text


def test_router_comparisons_publish_current_catalog_and_composable_litellm_stack(
    client: TestClient,
) -> None:
    litellm = client.get("/compare/litellm")
    litellm_seo = client.get("/litellm-alternative")
    openrouter = client.get("/compare/openrouter")

    assert litellm.status_code == litellm_seo.status_code == openrouter.status_code == 200
    assert "LiteLLM and TrustedRouter fit in the same stack." in litellm.text
    assert "Direct provider A" in litellm.text
    assert "TrustedRouter completes the map" in litellm.text
    assert public_catalog_claim() in litellm.text
    assert "Use LiteLLM in front of TrustedRouter." in litellm_seo.text
    assert f"{public_catalog_claim()} across 100+ providers" in openrouter.text
    assert f"TrustedRouter offers {public_catalog_claim()}" in openrouter.text


def test_paid_search_landing_pages_drive_a_runnable_first_call(
    client: TestClient,
) -> None:
    openai_page = client.get("/openai-compatible-llm-api")
    assert openai_page.status_code == 200
    assert "Keep the SDK. Change the base URL." in openai_page.text
    assert "import os" in openai_page.text
    assert 'model="trustedrouter/cheap"' in openai_page.text
    assert 'data-action="copy-code"' in openai_page.text
    assert openai_page.text.count("Start building") == 3
    assert "No card required." in openai_page.text
    assert '<a class="btn primary" href="/docs">' not in openai_page.text

    migration_page = client.get("/openrouter-alternative")
    assert migration_page.status_code == 200
    assert "Switch from OpenRouter in one base URL." in migration_page.text
    assert "import os" in migration_page.text
    assert migration_page.text.count("Start building") == 4
    assert "No card required." in migration_page.text
    assert '<a class="btn primary" href="/chat">' not in migration_page.text


def test_agent_discovery_surfaces_model_advisor_skill(client: TestClient) -> None:
    # The skill is discoverable from the homepage and the docs.
    for path in ["/", "/docs", "/docs/agent-setup"]:
        response = client.get(path)
        assert response.status_code == 200
        assert "Agent skill" in response.text or "model advisor playbook" in response.text
        assert "codex-skill" in response.text

    for path in ["/docs", "/docs/agent-setup"]:
        response = client.get(path)
        assert "https://github.com/Lore-Hex/LLM-advisor" in response.text
        assert (
            "https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md" in response.text
        )

    for path in ["/llms.txt", "/docs/llms.txt", "/docs/llms-full.txt"]:
        response = client.get(path)
        assert response.status_code == 200
        assert "Agent model-advisor skill/playbook" in response.text
        assert "trustedrouter-model-advisor" in response.text
        assert "https://github.com/Lore-Hex/LLM-advisor" in response.text


def test_model_advisor_skill_covers_privacy_region_filters_and_blog_context() -> None:
    skill_root = Path("skills/trustedrouter-model-advisor")
    skill_text = (skill_root / "SKILL.md").read_text()

    assert "https://github.com/Lore-Hex/LLM-advisor" in skill_text
    assert "https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md" in skill_text
    assert not (skill_root / "references/model-selection.md").exists()
    assert not (skill_root / "agents/openai.yaml").exists()


def test_choose_page_embeds_the_triangle_app(client: TestClient) -> None:
    response = client.get("/choose")

    assert response.status_code == 200
    # Hero + the embedded interactive tool.
    assert "Choose the right model for the job." in response.text
    assert "/static/choose-app.html" in response.text  # iframe src
    assert 'id="tr-choose-frame"' in response.text
    # The renamed privacy tier and the router-route payload show up in copy.
    assert "Trusted Execution Environment" in response.text
    assert "Tinfoil first" not in response.text
    assert "providers such as" not in response.text
    assert "trustedrouter/confidential" in response.text
    assert "trustedrouter/trusted" in response.text
    assert "trustedrouter/zdr" not in response.text
    assert "trustedrouter/fast" in response.text
    assert "trustedrouter/eu" in response.text
    assert "trustedrouter/synth" in response.text
    assert "trustedrouter/advisor" in response.text
    # Must unfurl with the tailored triangle social card (the PNG is checked
    # into static/og/, so _og_image_url resolves it rather than the default).
    assert 'property="og:title"' in response.text
    assert "/static/og/choose.png" in response.text
    # Trailing-slash + HEAD variants both resolve.
    assert client.head("/choose").status_code == 200
    assert client.get("/choose/", follow_redirects=False).status_code == 200


def test_choose_app_static_asset_is_served(client: TestClient) -> None:
    response = client.get("/static/choose-app.html")

    assert response.status_code == 200
    assert '<meta name="robots" content="noindex,follow">' in response.text
    assert '<link rel="canonical" href="https://trustedrouter.com/choose">' in response.text
    assert "Choose with route-level facts." in response.text
    assert "Upstream privacy floor" in response.text
    assert 'id="providerCount"' in response.text
    assert "/static/fonts/pelikan.css?v=1" in response.text
    assert "/static/choose-app.css?v=9" in response.text
    assert "/static/choose-app.js?v=22" in response.text
    assert '<h2 id="chartTitle">Intelligence, cost &amp; speed</h2>' in response.text
    assert "https://epoch.ai/eci" in response.text
    assert 'id="routeSearch"' in response.text
    assert "fonts.googleapis.com" not in response.text
    # Privacy floor defaults to Open (any provider), not ZDR.
    assert '<option value="0" selected>' in response.text

    script = client.get("/static/choose-app.js")
    assert script.status_code == 200
    assert 'const CATALOG_URL = "/choose/catalog.json"' in script.text
    assert "tr-choose-height" in script.text
    assert "/v1/models" not in script.text
    assert "/ai-iq/models.json" not in script.text
    assert "PROVIDER_LOOKUP" not in script.text
    assert "AI_IQ_LOOKUP" not in script.text
    assert "No upstream privacy floor is implied" not in response.text


def test_synth_playground_is_public_and_uses_browser_key_proxy(client: TestClient) -> None:
    response = client.get("/synth")

    assert response.status_code == 200
    assert "trustedrouter/synth" in response.text
    assert "Synthesize many models into one perfect frontier answer." in response.text
    assert 'apiBaseUrl: "https://api.trustedrouter.com/v1"' in response.text
    assert "/chat-proxy/" not in response.text
    assert "/internal/chat/issue-browser-key" in response.text
    assert "/static/fusion.css" in response.text
    assert "/static/fusion.js" in response.text
    assert "/static/og/synth.png" in response.text
    assert "TrustedRouter Synth compares a model panel and returns one answer" in response.text
    assert "synthesize_non_refusals" in response.text
    assert 'data-action="toggle-fusion-detail-layout"' in response.text
    assert "Judge and fallback judge" in response.text
    assert "Synthesizer and fallback synthesizer" in response.text
    assert "moonshotai/kimi-k2.6" in response.text
    assert "z-ai/glm-5.2" in response.text
    assert client.head("/synth").status_code == 200
    assert client.get("/synth/", follow_redirects=False).status_code == 200
    legacy = client.get("/fusion", follow_redirects=False)
    assert legacy.status_code == 301
    assert legacy.headers["location"] == "/synth"
    legacy_slash = client.get("/fusion/", follow_redirects=False)
    assert legacy_slash.status_code == 301
    assert legacy_slash.headers["location"] == "/synth"


def test_synth_docs_publish_current_gateway_shape(client: TestClient) -> None:
    response = client.get("/docs/synth")

    assert response.status_code == 200
    assert "trustedrouter/synth" in response.text
    assert "trustedrouter:synth" in response.text
    assert "analysis_models" in response.text
    assert "judge_models" in response.text
    assert "fallback_judges" in response.text
    assert "final_models" in response.text
    assert "fallback_final_models" in response.text
    assert "synthesize_non_refusals" in response.text
    assert "/static/og/synth.png" in response.text
    assert "judges with Kimi K2.7 Code" in response.text
    assert "synthesizes with GLM 5.2" in response.text
    assert "moonshotai/kimi-k2.7-code" in response.text
    assert "z-ai/glm-5.2" in response.text
    assert "minimax/minimax-m3" in response.text
    assert "google/gemma-4-31b-it" in response.text
    assert "deepseek/deepseek-v4-pro" in response.text
    assert "Final fallback can switch before the first byte" in response.text
    assert (
        "TrustedRouter stores billing and route metadata, never prompt/output content."
        in response.text
    )
    legacy = client.get("/docs/fusion", follow_redirects=False)
    assert legacy.status_code == 301
    assert legacy.headers["location"] == "/docs/synth"


def test_synth_docs_samples_configure_the_generic_model(client: TestClient) -> None:
    # The gateway rejects a bare trustedrouter/synth with 400: it needs a
    # preset or analysis_models. Every runnable sample must send one.
    response = client.get("/docs/synth")

    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    samples = [
        block.get_text()
        for block in page.select("pre code")
        if '"trustedrouter/synth"' in block.get_text()
    ]
    assert len(samples) == 3
    for sample in samples:
        assert "trustedrouter:synth" in sample
        assert re.search(r"preset\W+quality", sample)
    assert "extra_body={" in samples[1]
    assert "as unknown as OpenAI.Chat.ChatCompletionTool" in samples[2]
    assert "Without one the gateway returns 400." in response.text


def test_homepage_and_nav_link_to_choose(client: TestClient) -> None:
    assert 'href="/choose"' in client.get("/").text
    assert 'href="/choose"' in client.get("/models").text  # _base nav


def test_public_models_page_does_not_require_api_key(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # The page chips every host that serves a model; these three serve models
    # here on fixture routes, whatever they list today.
    for model_id, host in (
        ("moonshotai/kimi-k2.6", "kimi"),
        ("moonshotai/kimi-k2.6", "parasail"),
        ("google/gemma-4-31b-it", "tinfoil"),
    ):
        serve_on_fixture_route(monkeypatch, model_id, host, author=host)
    response = client.get("/models")

    assert response.status_code == 200
    assert "Public catalog" in response.text
    assert "trustedrouter/auto" in response.text
    assert "trustedrouter/eu" in response.text
    assert "API JSON remains" in response.text
    for slug, name in (("kimi", "Kimi"), ("parasail", "Parasail"), ("tinfoil", "Tinfoil")):
        links = BeautifulSoup(response.text, "html.parser").select(f'a.provider-chip[href="/providers/{slug}"]')
        assert any(name in link.get_text() for link in links)
        assert f'src="/static/provider-logos/{slug}.png"' in response.text
        assert f"<span>{name}</span>" in response.text
    assert BeautifulSoup(response.text, "html.parser").select('h2.models-name-title a[href="/models/moonshotai/kimi-k2.6"]')


def test_public_models_page_is_a_ranked_searchable_price_explorer(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # Featured models rank first, in their configured order; the three below
    # are carried here on fixture routes, whoever lists them today.
    for model_id, host in (
        ("z-ai/glm-5.3-flash", "zai"),
        ("moonshotai/kimi-k3", "kimi"),
        ("deepseek/deepseek-v4-pro-0813", "baseten"),
    ):
        serve_on_fixture_route(monkeypatch, model_id, host, author=host)
    response = client.get("/models")

    assert response.status_code == 200
    body = response.text
    assert 'type="search"' in body
    assert "data-model-search" in body
    assert "data-model-sort" in body
    assert "Cached input is shown only" in body
    for kind in ("text", "decision", "image", "video", "speech", "embeddings"):
        assert f'data-model-kind-tab="{kind}"' in body
    assert 'aria-label="Model catalog"' in body
    assert "/static/models.js" in body
    assert 'href="/for-developers"' in body
    assert 'data-signin-mode="signup">Start building</button>' in body
    assert 'href="/docs/quickstart"' not in body
    assert 'data-endpoints-url="/v1/models/z-ai/glm-5.3-flash/endpoints"' in body
    assert "100+ providers" in body
    assert public_catalog_claim() in body

    glm = body.index('data-model-id="z-ai/glm-5.3-flash"')
    kimi = body.index('data-model-id="moonshotai/kimi-k3"')
    deepseek = body.index('data-model-id="deepseek/deepseek-v4-pro-0813"')
    router_alias = body.index('data-model-id="trustedrouter/auto"')
    assert glm < kimi < deepseek < router_alias


def test_public_providers_page_has_search_and_collapsed_policy_notes(
    client: TestClient,
) -> None:
    response = client.get("/providers")

    assert response.status_code == 200
    assert 'type="search"' in response.text
    assert "data-provider-search" in response.text
    assert 'data-provider-row data-provider-id="tinfoil"' in response.text
    assert '<details class="provider-policy-details">' in response.text
    assert "Show policy" in response.text
    assert "Hide policy" in response.text
    assert "/static/providers.js" in response.text


def test_public_model_detail_lists_distinct_serving_providers(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    model_id = "moonshotai/kimi-k2.6"
    # Kimi serves K2.6 here on a fixture route, whatever it lists today.
    serve_on_fixture_route(monkeypatch, model_id, "kimi", author="kimi", upstream_id="kimi-k2.6")
    response = client.get(f"/models/{model_id}")

    assert response.status_code == 200
    assert '<h2 id="md-providers-heading">Providers</h2>' in response.text
    assert 'class="md-provider' in response.text
    assert "Cached input " in response.text
    assert "Usage</th>" not in response.text
    assert ">BYOK<" not in response.text
    assert "aiiq.org" not in response.text
    assert "It scores 116 on" not in response.text
    expected_providers = {
        endpoint.provider
        for endpoint in endpoints_for_model(model_id)
        if endpoint.usage_type == "Credits"
    }
    assert "kimi" in expected_providers
    soup = BeautifulSoup(response.text, "html.parser")
    for provider in expected_providers:
        page = "coreweave" if provider == "wandb" else provider
        assert soup.select_one(f'tr#provider-{provider}-details a[href="/providers/{page}"]') is not None


def test_byok_only_model_page_reports_no_credits_route(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # A model served only on a BYOK route, as a fixture: which hosts list Hy3
    # preview today, and how, is provider state.
    # The model's display name is fixture state too: serve_on_fixture_route
    # keeps a model the catalog already carries, and the catalog's name for it
    # follows whichever source lists it (it fell back to the bare id when
    # OpenRouter's snapshot dropped Hy3 preview on 2026-11-20, failing the
    # hourly price refresh's exact-SHA CI).
    from trusted_router.catalog import MODELS

    model_id = "tencent/hy3-preview"
    drop_routes(monkeypatch, model_id)
    monkeypatch.setitem(MODELS, model_id, Model(
        id=model_id, name="Tencent: Hy3 preview", provider="gmi", context_length=262_144,
    ))
    serve_on_fixture_route(monkeypatch, model_id, "gmi", author="gmi", usage_type="BYOK")
    response = client.get("/models/tencent/hy3-preview")

    assert response.status_code == 200
    assert "No Credits provider route is currently published" in response.text
    assert "no Credits provider route for Hy3 preview" in response.text
    assert "<th>Billing</th>" not in response.text
    assert ">BYOK<" not in response.text
    assert "BYOK only" not in response.text
    assert "lowest prepaid" not in response.text
    assert "No Credits provider route" in response.text


def test_public_partner_model_discloses_fixed_price_and_minimum(
    client: TestClient,
) -> None:
    response = client.get("/models/parasail/liberty-2.0")

    assert response.status_code == 200
    assert "$2/1M tokens" in response.text
    assert "$19/1M tokens" in response.text
    assert "$0.001 per successful request" in response.text


def test_public_model_pages_never_claim_tr_stores_content(client: TestClient) -> None:
    catalog = client.get("/models")
    detail = client.get("/models/moonshotai/kimi-k2.6")

    assert catalog.status_code == 200
    assert detail.status_code == 200
    assert "stores content" not in catalog.text.lower()
    assert "tr stores content" not in detail.text.lower()
    assert "Provider policy" in detail.text
    assert "Labels describe available provider routes, not every route." in catalog.text


def test_public_kimi_k3_page_separates_router_attestation_from_provider_e2ee(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # Moonshot's own row, served here on a fixture route.
    serve_on_fixture_route(monkeypatch, "moonshotai/kimi-k3", "kimi", author="kimi")
    catalog = client.get("/models")
    detail = client.get("/models/moonshotai/kimi-k3")

    assert catalog.status_code == 200
    assert detail.status_code == 200
    assert "TR router attested" not in catalog.text
    assert "Attested provider compute, end-to-end encryption and explicit zero retention" in catalog.text
    assert '<a class="md-inline-link" href="/trust">how we check privacy claims</a>' in detail.text
    assert "<th>TR router attested</th>" not in detail.text
    assert "<th>Attested</th>" not in detail.text
    assert "Provider policy" in detail.text
    moonshot_row = BeautifulSoup(detail.text, "html.parser").select_one("tr#provider-kimi-details")
    assert moonshot_row is not None
    assert moonshot_row.select_one('a[href="/providers/kimi"]') is not None
    assert "privacy unknown" in moonshot_row.get_text()
    assert "provider E2EE" not in moonshot_row.get_text()


def test_single_provider_model_shows_provider_posture_not_variation(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # A model one provider serves, on a fixture route: Novita, whose privacy
    # posture is unknown.
    serve_on_fixture_route(monkeypatch, "fixture/novita-only", "novita", author="novita")
    detail = client.get("/models/fixture/novita-only")

    assert detail.status_code == 200
    assert "Novita AI" in detail.text
    assert "privacy unknown" in detail.text
    assert "varies by provider" not in detail.text
    assert "varies by route" not in detail.text


def test_phala_pages_do_not_claim_verified_provider_e2ee(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # A chat route bearing the phala/* namespace alone never earns the badge.
    drop_routes(monkeypatch, "qwen/qwen3-embedding-8b-phala")
    serve_on_fixture_route(
        monkeypatch, "fixture/phala-confidential", "phala", author="phala",
        upstream_id="phala/fixture-confidential",
    )
    provider = client.get("/providers/phala")
    detail = client.get("/models/fixture/phala-confidential")

    assert provider.status_code == 200
    assert 'Verified confidential inference</th><td><span class="pill ">Not verified</span>' in provider.text
    assert "does not yet verify the complete receipt chain" in provider.text
    assert detail.status_code == 200
    assert "provider E2EE not verified" in detail.text


@pytest.mark.catalog_as_built
def test_public_meta_model_detail_renders_orchestration_components(
    client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    # GLM 5.3 Fast is carried here on a fixture route (on Z.ai, which no
    # retirement names), so the page renders the published graph whatever its
    # live hosts list today.
    serve_on_fixture_route(monkeypatch, "z-ai/glm-5.3-fast", "zai", author="zai")
    response = client.get("/models/trustedrouter/socrates-1.1")

    assert response.status_code == 200
    assert "TrustedRouter Socrates 1.1" in response.text
    assert '<span class="pill">advisor</span>' in response.text
    assert '<span class="pill">named preset</span>' in response.text
    assert "Models used by this orchestration" in response.text
    if catalog_predates(XIAOMI_MIMO_V25_PRO_ULTRASPEED_RETIREMENT_AT):
        assert "xiaomi/mimo-v2.5-pro-ultraspeed" in response.text
    else:
        assert "xiaomi/mimo-v2.5-pro-ultraspeed" not in response.text
    assert "minimax/minimax-m3" in response.text
    assert "z-ai/glm-5.3-fast" in response.text
    assert "deepseek/deepseek-v4-flash" in response.text
    assert "trustedrouter/zeus-1.0" in response.text
    assert "Model not found" not in response.text
    assert "/models/trustedrouter/socrates-1.1/providers" not in response.text

    rolling = client.get("/models/trustedrouter/socrates")
    assert rolling.status_code == 200
    assert '<span class="pill">advisor</span>' in rolling.text
    assert '<span class="pill">rolling alias</span>' in rolling.text
    assert 'Canonical: <a href="/models/trustedrouter/socrates-3.0"' in rolling.text


@pytest.mark.catalog_as_built
def test_public_k3_combo_pages_render_exact_graphs(
    client: TestClient, monkeypatch: MonkeyPatch,
) -> None:
    # Preserve the full graph assertion independently of Atlas inventory.
    serve_on_fixture_route(monkeypatch, "xiaomi/mimo-v2.5-pro", "atlas-cloud", author="xiaomi")
    prometheus = client.get("/models/trustedrouter/prometheus-2.0")
    assert prometheus.status_code == 200
    assert "TrustedRouter Prometheus 2.0" in prometheus.text
    assert "minimax/minimax-m3" in prometheus.text
    assert "moonshotai/kimi-k3" in prometheus.text
    assert "z-ai/glm-5.2" in prometheus.text
    assert "deepseek/deepseek-v4-pro" in prometheus.text
    assert "xiaomi/mimo-v2.5-pro" in prometheus.text

    openpatcher = client.get("/models/trustedrouter/openpatcher-g2")
    assert openpatcher.status_code == 200
    assert "TrustedRouter OpenPatcher-G2" in openpatcher.text
    assert "moonshotai/kimi-k3" in openpatcher.text
    assert "google/gemma-4-31b-it" in openpatcher.text
    assert "trustedrouter/prometheus-2.0" in openpatcher.text

    openpatcher_s2 = client.get("/models/trustedrouter/openpatcher-s2")
    assert openpatcher_s2.status_code == 200
    assert "TrustedRouter OpenPatcher-S2" in openpatcher_s2.text
    assert "moonshotai/kimi-k3" in openpatcher_s2.text
    assert "z-ai/glm-5.2" in openpatcher_s2.text

    iris = client.get("/models/trustedrouter/iris-2.0")
    assert iris.status_code == 200
    assert "TrustedRouter Iris 2.0" in iris.text
    assert "minimax/minimax-m3" in iris.text
    assert "moonshotai/kimi-k3" in iris.text
    assert "deepseek/deepseek-v4-pro" in iris.text

    plato = client.get("/models/trustedrouter/plato-pro-2.0")
    assert plato.status_code == 200
    assert "TrustedRouter Plato Pro 2.0" in plato.text
    assert "z-ai/glm-5.2" in plato.text
    assert "trustedrouter/prometheus-2.0" in plato.text


@pytest.mark.catalog_as_built
def test_public_prometheus_omits_delisted_mimo(client: TestClient, monkeypatch: MonkeyPatch) -> None:
    from trusted_router.catalog import MODELS

    model = "xiaomi/mimo-v2.5-pro"
    drop_routes(monkeypatch, model)
    monkeypatch.delitem(MODELS, model, raising=False)
    page = client.get("/models/trustedrouter/prometheus-2.0")
    assert page.status_code == 200
    assert model not in page.text
    assert "moonshotai/kimi-k3" in page.text


def test_public_athena_model_detail_hides_orchestration_components(client: TestClient) -> None:
    response = client.get("/models/trustedrouter/athena")

    assert response.status_code == 200
    assert "TrustedRouter Athena" in response.text
    assert "Models used by this orchestration" not in response.text
    assert "z-ai/glm-5.3-fast" not in response.text
    assert "moonshotai/kimi-k2.7-code" not in response.text
    assert "trustedrouter/prometheus-1.0-1m" not in response.text
    assert "Model not found" not in response.text


def test_polyphemus_page_uses_routing_neutral_publisher(client: TestClient) -> None:
    from trusted_router.catalog import MODELS
    from trusted_router.polyphemus import MODEL_ID

    response = client.get(f"/models/{MODEL_ID}")

    assert response.status_code == 200
    assert "telluvian" not in response.text.lower()
    assert 'href="/providers/trustedrouter"' in response.text
    assert "TrustedRouter selects a model for your task" in response.text
    assert "$0.05 per million selector prompt tokens" in response.text
    assert "estimated from the serialized conversation and tools" in response.text
    assert "Open privacy tier, not ZDR or Verified" in response.text
    assert "same session_id" in response.text
    assert "one hour of inactivity" in response.text
    assert "without a selector fee" in response.text
    soup = BeautifulSoup(response.text, "html.parser")
    structured_data = json.loads(soup.select_one('script[type="application/ld+json"]').string)
    service = next(item for item in structured_data["@graph"] if item["@type"] == "Service")
    assert service["brand"]["name"] == "TrustedRouter"
    logo_path = "/static/provider-logos/trustedrouter.png"
    assert service["brand"]["logo"].endswith(logo_path)
    assert client.get(logo_path).status_code == 200
    assert client.get("/providers/trustedrouter").status_code == 200
    # Presentation must not change admission, provider credentials, or billing.
    assert MODELS[MODEL_ID].provider == "telluvian"
    endpoint = endpoints_for_model(MODEL_ID)[0]
    assert endpoint.provider == "telluvian"
    assert endpoint.prompt_price_microdollars_per_million_tokens == 50_000


def test_model_publisher_keeps_host_privacy_and_partner_branding() -> None:
    from trusted_router.catalog import MODELS
    from trusted_router.dashboard import _model_view
    from trusted_router.polyphemus import MODEL_ID

    polyphemus = _model_view(MODELS[MODEL_ID], test_mode=True)
    assert polyphemus["publisher_slug"] == "trustedrouter"
    assert polyphemus["provider_zero_data_retention"] is False
    assert polyphemus["provider_e2ee"] is False
    partner = _model_view(MODELS["parasail/liberty-2.0"], test_mode=True)
    assert partner["publisher_slug"] == "parasail"


def test_polyphemus_publisher_does_not_invent_an_available_route(monkeypatch: MonkeyPatch) -> None:
    from trusted_router import dashboard
    from trusted_router.catalog import MODELS
    from trusted_router.polyphemus import MODEL_ID

    monkeypatch.setattr(dashboard, "endpoints_for_model", lambda _model_id: [])
    model = MODELS[MODEL_ID]
    evidence = dashboard._model_route_evidence(model, test_mode=True)
    faq = dict(dashboard._model_faq_items(model, route_evidence=evidence))
    assert "no Credits provider route" in faq[f"Which providers serve {model.name}?"]


@pytest.mark.parametrize("model_id", sorted(set(META_MODEL_IDS) & set(MODELS)))
def test_an_alias_page_gives_one_price_everywhere(model_id: str) -> None:
    """The answers and the search data said $0 and "no public price" beside the right range."""
    from trusted_router import dashboard

    model = MODELS[model_id]
    shown = dashboard._model_view(model)
    faq = dict(dashboard._model_faq_items(model, route_evidence=dashboard._model_route_evidence(model)))
    cost = next(answer for question, answer in faq.items() if question.startswith("How much"))
    offer = dashboard._model_service_node(Settings(), model, "https://example.test").get("offers")
    lowest = str(shown["prompt_price"]).split("/1M")[0]
    # The table of all models prefers the price it sorts by to the range.
    in_table = [shown[f"{side}_price_sort"] for side in ("prompt", "completion")]
    for price, side in zip(in_table, ("prompt", "completion"), strict=True):
        text = str(shown[f"{side}_price"])
        assert (price is None) is (not text.startswith("$")), side
        assert price is None or text.split(" to ")[0] == dashboard._price(int(str(price))), side
    if lowest.startswith("$"):
        assert f"{shown['prompt_price']}" in cost
        assert isinstance(offer, dict)
        assert dashboard._price(round(float(offer["price"]) * 1_000_000)) == f"{lowest}/1M"
    else:
        # The panel or the free models of the day decide: a search result must not say $0.
        assert offer is None
        assert "$" not in cost


def test_public_model_detail_uses_service_structured_data(client: TestClient) -> None:
    response = client.get("/models/moonshotai/kimi-k2.6")

    assert response.status_code == 200
    match = re.search(
        r'<script type="application/ld\+json"[^>]*>(?P<payload>.*?)</script>',
        response.text,
    )
    assert match is not None
    payload = json.loads(match.group("payload"))
    graph = {item["@type"]: item for item in payload["@graph"]}
    service = graph["Service"]
    assert service["offers"]["@type"] == "Offer"
    assert service["serviceType"] == "AI model routing API"
    assert graph["BreadcrumbList"]["itemListElement"][-1]["name"] == "MoonshotAI: Kimi K2.6"
    assert "aggregateRating" not in service
    assert "review" not in service
    assert "hasMerchantReturnPolicy" not in service["offers"]
    assert "shippingDetails" not in service["offers"]


def test_dashboard_links_to_public_models_not_keyed_api_catalog(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    hrefs = {anchor["href"] for anchor in page.select("a[href]")}
    # Core invariant: the homepage links to the PUBLIC models page, never the
    # keyed API catalog.
    assert "/models" in hrefs
    api_base_url = client.app.state.settings.api_base_url
    assert not any(href.startswith(f"{api_base_url}/models") for href in hrefs)
    assert "/eu" in hrefs
    # The primary call to action opens sign-up and falls back to key creation.
    cta = page.select_one("#top a[data-homepage-cta]")
    assert cta is not None
    assert cta["href"] == "/console/api-keys"
    assert cta["data-action"] == "open-signin" and cta["data-signin-mode"] == "signup"
    # The migration sample points at the configured API base URL and shows
    # the real privacy parameter, so copying it works.
    migrate = page.select_one("section#migrate").get_text()
    assert f'base_url="{api_base_url}"' in migrate
    assert '"min_privacy": "confidential"' in migrate
    assert page.select_one(".brand-mark")
    assert page.select_one('link[rel="stylesheet"][href^="/static/homepage/homepage-landscape.css?v="]')


def test_public_docs_explain_hard_confidential_e2ee_filter(client: TestClient) -> None:
    docs = client.get("/docs")
    providers = client.get("/providers")
    agent_setup = client.get("/docs/agent-setup")

    assert docs.status_code == providers.status_code == agent_setup.status_code == 200
    assert "<title>TrustedRouter API Docs: Quickstart and SDKs</title>" in docs.text
    assert '<span class="title-full">TrustedRouter API Docs: Quickstart and SDKs</span></h1>' in docs.text
    assert '"min_privacy": "confidential"' in docs.text
    assert "<code>e2e</code> and <code>e2ee</code>" in docs.text
    assert "Verified requires all three on the same route" in docs.text
    assert "end-to-end encryption and explicit zero data retention" in docs.text
    assert "Missing or false ZDR makes a route ineligible" in docs.text
    assert "Unsupported model/provider combinations fail closed" in docs.text
    assert 'provider.min_privacy = "confidential"' in providers.text
    assert "these hard filters fail closed" in providers.text
    assert 'provider.min_privacy = "confidential"' in agent_setup.text


def test_eu_host_renders_eu_landing_page(client: TestClient) -> None:
    response = client.get("/", headers={"host": "eu.trustedrouter.com"})

    assert response.status_code == 200
    assert "Use the EU gateway and an EU-focused model alias." in response.text
    assert "https://api-europe-west4.quillrouter.com/v1" in response.text


def test_revenue_loop_docs_define_google_sheet_and_interview_rules() -> None:
    root = Path(__file__).resolve().parents[1]
    loop_doc = (root / "docs/revenue-loop.md").read_text()
    interview_doc = (root / "docs/founder-interview.md").read_text()
    sheet_csv = (root / "docs/revenue-loop-google-sheet.csv").read_text()

    assert "Google Sheets is the CRM source of truth" in loop_doc
    assert "Do not send outreach without human approval" in loop_doc
    assert "Do not paraphrase claims" in interview_doc
    assert "approved_message" in sheet_csv
    assert "opt_out" in sheet_csv


@pytest.mark.live_catalog
def test_media_catalog_prices_match_provider_and_model_pages(client: TestClient) -> None:
    from trusted_router.catalog import MODELS
    from trusted_router.model_kinds import media_price

    catalog = BeautifulSoup(client.get("/models?makes=image").text, "html.parser")
    # The first priced image model and the first priced video model in the list. Not fixed IDs:
    # a scheduled provider cutover can leave a given model with no per-image or per-second price.
    checked: dict[str, str] = {}
    for row in catalog.select('[data-model-card][data-kind="image"], [data-model-card][data-kind="video"]'):
        model_id = row["data-model-id"]
        if row["data-kind"] in checked or model_id not in MODELS:
            continue
        model = MODELS[model_id]
        providers = [
            ep.provider for ep in endpoints_for_model(model_id) if ep.usage_type == "Credits"
        ]
        price = media_price(model, providers)
        if not price:
            continue
        assert "/image" in price or "/sec" in price
        assert price in row.select_one('[data-col="price"]').get_text()
        assert row.select_one("h2 a")["href"] == f"/models/{model_id}"
        detail = client.get(f"/models/{model_id}")
        assert detail.status_code == 200
        assert price in detail.text
        provider = next(p for p in providers if media_price(model, [p]))
        provider_page = client.get(f"/providers/{provider}")
        assert provider_page.status_code == 200
        assert media_price(model, [provider]) in provider_page.text
        checked[row["data-kind"]] = model_id
    assert set(checked) == {"image", "video"}, checked
