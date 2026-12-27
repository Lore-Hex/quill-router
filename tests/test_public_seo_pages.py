from __future__ import annotations

import html as html_lib
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router.catalog_data import Model
from trusted_router.dashboard import (
    MODEL_COMPARE_PAGE_SIZE,
    OPENROUTER_PAID_LANDING_PATHS,
    OPENROUTER_PAID_LANDING_VARIANTS,
    _seo_comparison_title,
    assigned_openrouter_landing_path,
)
from trusted_router.homepage import fill_catalog_claim, public_catalog_claim
from trusted_router.marketing_experiments import (
    GOOGLE_SEARCH_CELLS_BY_ID,
    GOOGLE_SEARCH_EXPERIMENT_ID,
    google_search_wave,
)
from trusted_router.routes.public import INDEXNOW_KEY


@pytest.fixture
def isolated_comparison_catalog() -> Iterator[None]:
    from trusted_router.dashboard import (
        _model_comparison_index,
        _model_comparison_neighbor_index,
        _model_comparison_pairs,
    )

    # Alias tests temporarily alter MODELS; derived indexes must not outlive it.
    caches = (_model_comparison_pairs, _model_comparison_index, _model_comparison_neighbor_index)
    for cache in caches:
        cache.cache_clear()
    try:
        yield
    finally:
        for cache in caches:
            cache.cache_clear()


@pytest.mark.parametrize("path", ["/", "/models", "/providers", "/token-exchange"])
def test_public_footer_links_to_token_exchange(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    footer = response.text.split('<footer class="site-footer"', maxsplit=1)[1].split("</footer>", maxsplit=1)[0]
    assert 'href="https://thetokenexchange.com/"' in footer


@pytest.mark.parametrize("path", ["/", "/models", "/providers", "/trust"])
def test_public_footer_external_links(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    footer = response.text.split('<footer class="site-footer"', maxsplit=1)[1].split("</footer>", maxsplit=1)[0]
    assert 'href="/leaderboard/ultrafast"' in footer
    if path == "/":
        soup = BeautifulSoup(response.text, "html.parser")
        assert soup.select_one('#models a[href="/leaderboard/ultrafast"]')
        assert soup.select_one('#model-search a[href="/leaderboard/ultrafast"]')
    assert footer.count('href="https://encrypteveryprompt.org/">Encrypt Every Prompt</a>') == 1
    assert footer.count('href="https://jperla.com/">Created by Joseph Perla</a>') == 1
    assert footer.count('href="https://apps.apple.com/us/app/lore-games/id6764746044">Lore Games for iPhone</a>') == 1
    assert 'letsencrypt.ai' not in footer


def test_robots_and_sitemap_are_public(client: TestClient) -> None:
    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Sitemap: https://trustedrouter.com/sitemap.xml" in robots.text
    assert "Disallow: /console" in robots.text
    assert "Disallow: /v1/" in robots.text

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert sitemap.headers["content-type"].startswith("application/xml")
    assert "<sitemapindex" in sitemap.text
    for child in [
        "/sitemap-core.xml",
        "/sitemap-providers.xml",
        "/sitemap-models.xml",
        "/sitemap-comparisons.xml",
    ]:
        assert f"<loc>https://trustedrouter.com{child}</loc>" in sitemap.text
    # Lastmod carries a real content date or nothing; the index cannot know one cheaply.
    assert "<lastmod>" not in sitemap.text

    core = client.get("/sitemap-core.xml")
    assert core.status_code == 200
    assert "<urlset" in core.text
    assert "<loc>https://trustedrouter.com/eu</loc>" in core.text
    assert "<loc>https://trustedrouter.com/about</loc>" in core.text
    assert "<loc>https://trustedrouter.com/contact</loc>" in core.text
    assert "<loc>https://trustedrouter.com/privacy</loc>" in core.text
    assert "<loc>https://trustedrouter.com/trust</loc>" in core.text
    assert "<loc>https://trustedrouter.com/api/reference</loc>" in core.text
    assert "<loc>https://trustedrouter.com/docs/x402</loc>" in core.text
    assert "<loc>https://trustedrouter.com/openai-compatible-llm-api</loc>" in core.text
    assert "<loc>https://trustedrouter.com/kimi-k2-api</loc>" in core.text
    assert "<loc>https://trustedrouter.com/gemini-flash-alternative</loc>" in core.text
    assert "<loc>https://trustedrouter.com/llm-provider-latency-benchmarks</loc>" in core.text
    assert "<loc>https://trustedrouter.com/blog</loc>" in core.text
    assert "<loc>https://trustedrouter.com/llms.txt</loc>" in core.text
    assert (
        "<loc>https://trustedrouter.com/blog/frontier-fusion-mythos-target</loc>" not in core.text
    )
    assert "<loc>https://trustedrouter.com/blog/fusion-evals-open-source</loc>" in core.text
    assert (
        "<loc>https://trustedrouter.com/blog/keep-doing-biology-with-prometheus</loc>" in core.text
    )
    assert (
        "<loc>https://trustedrouter.com/blog/trustedrouter-mcp-llm-advisor</loc>" in core.text
    )
    assert (
        "<loc>https://trustedrouter.com/blog/open-source-open-source-open-source</loc>" in core.text
    )
    assert (
        "<loc>https://trustedrouter.com/blog/frontier-smart-cheap-fast-pick-3-open-source</loc>"
        in core.text
    )
    assert (
        "<loc>https://trustedrouter.com/blog/openpatcher-s1-exploitbench-cve-2024-2887</loc>"
        in core.text
    )
    assert (
        "<loc>https://trustedrouter.com/blog/how-confidential-computing-protects-ai-prompts</loc>"
        in core.text
    )
    assert "<loc>https://trustedrouter.com/blog/sign-in-with-trustedrouter</loc>" in core.text
    assert "<loc>https://trustedrouter.com/docs/synth</loc>" in core.text
    assert "<loc>https://trustedrouter.com/docs/fusion</loc>" not in core.text
    assert "<loc>https://trustedrouter.com/fusion</loc>" not in core.text
    assert "<loc>https://trustedrouter.com/compare/models</loc>" in core.text
    assert "<loc>https://trustedrouter.com/compare</loc>" in core.text
    assert "<loc>https://trustedrouter.com/compare/cloudflare-ai-gateway</loc>" in core.text
    assert "<loc>https://trustedrouter.com/resources</loc>" in core.text
    assert "<loc>https://trustedrouter.com/new-york-token-exchange</loc>" in core.text
    assert "<loc>https://trustedrouter.com/badge</loc>" in core.text
    assert "<loc>https://trustedrouter.com/customers/robot-robot-human</loc>" in core.text
    assert "<loc>https://trustedrouter.com/careers</loc>" in core.text
    assert "<loc>https://trustedrouter.com/confidential-cowork</loc>" not in core.text

    models = client.get("/sitemap-models.xml")
    assert models.status_code == 200
    assert models.text.count("<url>") >= 200
    assert "<loc>https://trustedrouter.com/models/minimax/minimax-m3</loc>" in models.text
    # minimax-m3 now has cited benchmark scores, so its /benchmarks page is indexed.
    assert (
        "<loc>https://trustedrouter.com/models/minimax/minimax-m3/benchmarks</loc>" in models.text
    )
    assert "<loc>https://trustedrouter.com/models/minimax/minimax-m3/providers</loc>" in models.text
    assert "<loc>https://trustedrouter.com/models/minimax/minimax-m3/pricing</loc>" in models.text
    assert (
        "<loc>https://trustedrouter.com/models/minimax/minimax-m3/uptime</loc>" not in models.text
    )
    assert "<loc>https://trustedrouter.com/models/minimax/minimax-m3/api</loc>" not in models.text
    assert "<loc>https://trustedrouter.com/models/qwen/qwen-3-8-27b/pricing</loc>" not in models.text

    providers = client.get("/sitemap-providers.xml")
    assert providers.status_code == 200
    assert "<loc>https://trustedrouter.com/providers/minimax</loc>" in providers.text

    comparisons = client.get("/sitemap-comparisons.xml")
    assert comparisons.status_code == 200
    assert "<loc>https://trustedrouter.com/compare/models/page/2</loc>" in comparisons.text
    combined = sitemap.text + core.text + models.text + providers.text + comparisons.text
    assert "trustedrouter/monitor" not in combined
    assert "openrouter.ai" not in combined


def test_sitemap_lastmod_is_a_real_content_date(client: TestClient) -> None:
    from datetime import UTC, datetime

    from trusted_router import dashboard
    from trusted_router.content.blog import published_posts
    from trusted_router.public_model_history import model_history

    core = client.get("/sitemap-core.xml").text
    # Pages without a recorded content date carry no lastmod rather than today's.
    assert "<loc>https://trustedrouter.com/about</loc><changefreq>" in core
    assert "<lastmod>" not in client.get("/sitemap-providers.xml").text
    assert (
        "<loc>https://trustedrouter.com/openrouter-alternative</loc>"
        f"<lastmod>{dashboard.OPENROUTER_ALTERNATIVES_UPDATED_ON}</lastmod>"
    ) in core
    assert (
        "<loc>https://trustedrouter.com/compare/openrouter</loc>"
        f"<lastmod>{dashboard.COMPETITOR_COMPARISONS_VERIFIED_ON}</lastmod>"
    ) in core
    post = published_posts()[0]
    assert f"<loc>https://trustedrouter.com{post.href}</loc><lastmod>{post.published_date}</lastmod>" in core

    # Live model and comparison pages show prices and measurements that change
    # without a recorded date, so they carry no lastmod. Archives keep the
    # date the model left the catalog.
    today = datetime.now(UTC).date().isoformat()
    models = client.get("/sitemap-models.xml").text
    archived = live = 0
    for loc, lastmod in re.findall(r"<loc>https://trustedrouter\.com/models/([^<]+)</loc>(?:<lastmod>([^<]+)</lastmod>)?", models):
        history = model_history(loc)
        if history:
            assert lastmod == history.removed <= today
            archived += 1
        else:
            assert lastmod == "", loc
            live += 1
    assert archived >= 50 and live >= 100
    comparisons = client.get("/sitemap-comparisons.xml").text
    dated = re.findall(r"<loc>https://trustedrouter\.com/compare/models/([^<]+)</loc><lastmod>([^<]+)</lastmod>", comparisons)
    assert dated
    for path, lastmod in dated:
        pair = tuple(path.split("/vs/"))
        removed = [h.removed for mid in pair if (h := model_history(mid))]
        assert removed and lastmod == max(removed) <= today, path


@pytest.mark.provider_health
def test_the_kimi_k26_glm_52_comparison_is_still_in_the_sitemap(client: TestClient) -> None:
    # Live catalog state: the sitemap lists the pairs of the models with the
    # most routes today. test_robots_and_sitemap_are_public checks the sitemaps.
    comparisons = client.get("/sitemap-comparisons.xml")
    assert comparisons.status_code == 200
    assert (
        "<loc>https://trustedrouter.com/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.2</loc>"
        in comparisons.text
    )


def test_public_pages_are_gzip_compressed(client: TestClient) -> None:
    response = client.get("/models", headers={"accept-encoding": "gzip"})

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers.get("vary", "")
    assert public_catalog_claim() in response.text


def test_public_host_aliases_redirect_to_the_canonical_marketing_host(
    client: TestClient,
) -> None:
    www = client.get(
        "/api/reference?group=models",
        headers={"host": "www.trustedrouter.com"},
        follow_redirects=False,
    )
    assert www.status_code == 308
    assert www.headers["location"] == "https://trustedrouter.com/api/reference?group=models"

    escaped_status_link = client.get(
        "/providers/minimax",
        headers={"host": "status.trustedrouter.com"},
        follow_redirects=False,
    )
    assert escaped_status_link.status_code == 308
    assert escaped_status_link.headers["location"] == (
        "https://trustedrouter.com/providers/minimax"
    )

    status_json = client.get(
        "/status.json",
        headers={"host": "status.trustedrouter.com"},
        follow_redirects=False,
    )
    assert status_json.status_code == 200


def test_api_reference_declares_one_query_independent_canonical(
    client: TestClient,
) -> None:
    response = client.get("/api/reference?group=models&utm_source=test")

    assert response.status_code == 200
    assert response.text.count('rel="canonical"') == 1
    assert '<link rel="canonical" href="https://trustedrouter.com/api/reference">' in response.text
    assert "<title>TrustedRouter API Reference: Endpoints and Schemas</title>" in response.text
    assert '<meta name="description"' in response.text
    assert 'property="og:title"' in response.text
    assert '<html lang="en">' in response.text
    assert 'aria-label="TrustedRouter API reference links"' in response.text
    assert "<h1" in response.text
    assert "TrustedRouter API reference</h1>" in response.text
    for path in ["/docs", "/models", "/security", "/"]:
        assert f'href="{path}"' in response.text


@pytest.mark.parametrize(
    ("path", "canonical", "expected_copy"),
    (
        (
            "/openrouter-alternative/quickstart",
            "/openrouter-alternative",
            "Keep your SDK. Switch the base URL.",
        ),
        (
            "/private-llm-api/quickstart",
            "/private-llm-api",
            "Make one private API call in 60 seconds.",
        ),
    ),
)
def test_paid_landing_experiments_are_noindex_and_canonical(
    client: TestClient,
    path: str,
    canonical: str,
    expected_copy: str,
) -> None:
    response = client.get(f"{path}?utm_source=google&utm_content=landing_test")

    assert response.status_code == 200
    assert expected_copy in response.text
    assert '<meta name="robots" content="noindex,follow">' in response.text
    assert response.text.count('rel="canonical"') == 1
    assert (
        f'<link rel="canonical" href="https://trustedrouter.com{canonical}">'
        in response.text
    )
    assert 'data-action="open-signin"' in response.text

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert f"https://trustedrouter.com{path}" not in sitemap.text


def test_openrouter_paid_landing_variants_are_distinct_and_noindex(
    client: TestClient,
) -> None:
    rendered_headlines: set[str] = set()
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200

    for slug, variant in OPENROUTER_PAID_LANDING_VARIANTS.items():
        path = f"/openrouter-alternative/lp/{slug}"
        response = client.get(
            f"{path}?utm_source=google&utm_campaign=openrouter_lp_multi_20260822"
        )

        assert response.status_code == 200
        assert fill_catalog_claim(variant.headline) in response.text
        assert f'model="{variant.model_id}"' in response.text
        assert variant.cta in response.text
        assert '<meta name="robots" content="noindex,follow">' in response.text
        assert response.text.count('rel="canonical"') == 1
        assert (
            '<link rel="canonical" '
            'href="https://trustedrouter.com/openrouter-alternative">'
            in response.text
        )
        assert f"https://trustedrouter.com{path}" not in sitemap.text
        rendered_headlines.add(variant.headline)

    assert len(rendered_headlines) == len(OPENROUTER_PAID_LANDING_VARIANTS)


def test_openrouter_experiment_router_is_sticky_and_preserves_campaign_query(
    client: TestClient,
) -> None:
    query = (
        "utm_source=google&utm_medium=paid_search&"
        "utm_campaign=openrouter_lp_multi_20260822&"
        "utm_content=openrouter_exact_control&gclid=test-click-123"
    )
    first = client.get(
        f"/openrouter-alternative/experiment?{query}",
        follow_redirects=False,
    )
    second = client.get(
        f"/openrouter-alternative/experiment?{query}",
        follow_redirects=False,
    )

    assert first.status_code == 307
    assert second.status_code == 307
    assert first.headers["location"] == second.headers["location"]
    assert first.headers["cache-control"] == "private, no-store"
    assert first.headers["vary"] == "cookie"
    destination = urlsplit(first.headers["location"])
    assert destination.path.startswith("/openrouter-alternative/test/")
    parsed_query = parse_qs(destination.query)
    for name, values in parse_qs(query).items():
        assert parsed_query[name] == values
    assert parsed_query["tr_exp"] == [GOOGLE_SEARCH_EXPERIMENT_ID]
    cell_id = parsed_query["tr_cell"][0]
    assert cell_id in {cell.cell_id for cell in google_search_wave(0)}
    assert destination.path.endswith(cell_id)

    rendered = client.get(first.headers["location"])
    assert rendered.status_code == 200
    assert 'data-action="open-signin"' in rendered.text


@pytest.mark.parametrize(
    "campaign",
    ["openrouter_alternative_exact", "openrouter_lp_multi_20260822"],
)
def test_openrouter_paid_campaign_enters_landing_experiment_without_ad_edit(
    client: TestClient,
    campaign: str,
) -> None:
    query = (
        "utm_source=google&utm_medium=cpc&"
        f"utm_campaign={campaign}&utm_term=openrouter+alternative&"
        "utm_content=search&gclid=paid-click-123"
    )

    response = client.get(
        f"/openrouter-alternative?{query}",
        follow_redirects=False,
    )

    assert response.status_code == 307
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "cookie"
    destination = urlsplit(response.headers["location"])
    assert destination.path.startswith("/openrouter-alternative/test/")
    parsed_query = parse_qs(destination.query)
    for name, values in parse_qs(query).items():
        assert parsed_query[name] == values
    assert parsed_query["tr_exp"] == [GOOGLE_SEARCH_EXPERIMENT_ID]
    assert parsed_query["tr_cell"][0] in GOOGLE_SEARCH_CELLS_BY_ID


def test_openrouter_non_experiment_campaign_keeps_canonical_page(
    client: TestClient,
) -> None:
    response = client.get(
        "/openrouter-alternative?utm_source=google&utm_campaign=seo_baseline"
    )

    assert response.status_code == 200
    assert "OpenRouter Alternatives: OpenAI-Compatible Hosted APIs" in response.text


def test_openrouter_experiment_assignment_reaches_every_arm() -> None:
    assigned = {
        assigned_openrouter_landing_path(f"anonymous-{index}")
        for index in range(600)
    }

    assert assigned == set(OPENROUTER_PAID_LANDING_PATHS)
    assert assigned_openrouter_landing_path("stable-person") == (
        assigned_openrouter_landing_path("stable-person")
    )


def test_openrouter_experiment_v2_has_exactly_two_activation_arms() -> None:
    assert OPENROUTER_PAID_LANDING_PATHS == (
        "/openai-compatible-llm-api",
        "/openrouter-alternative/quickstart",
    )
    assignments = [
        assigned_openrouter_landing_path(f"balance-check-{index}")
        for index in range(1_000)
    ]
    for path in OPENROUTER_PAID_LANDING_PATHS:
        assert 450 <= assignments.count(path) <= 550


def test_openrouter_experiment_honors_global_privacy_control(
    client: TestClient,
) -> None:
    response = client.get(
        "/openrouter-alternative/experiment?utm_source=google",
        headers={"sec-gpc": "1"},
        follow_redirects=False,
    )

    assert response.status_code == 307
    assert response.headers["location"].startswith(
        "/openai-compatible-llm-api?"
    )
    assert "tr_attribution=" not in response.headers.get("set-cookie", "")


def test_unknown_openrouter_landing_variant_is_a_real_404(
    client: TestClient,
) -> None:
    response = client.get("/openrouter-alternative/lp/unknown", headers={"accept": "text/html"})

    assert response.status_code == 404
    assert "Page Not Found" in response.text

    agent = client.get("/openrouter-alternative/lp/unknown", headers={"accept": "*/*"})

    assert agent.status_code == 404
    assert agent.headers["content-type"].startswith("text/markdown")
    assert "/llms.txt" in agent.text


def test_public_footer_links_to_canonical_trust_page(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    footer = response.text.split('<footer class="site-footer"', maxsplit=1)[1].split("</footer>", maxsplit=1)[0]
    assert 'href="/trust"' in footer
    assert "https://trust.trustedrouter.com" not in footer


def test_models_reference_executes_against_canonical_api_host(
    client: TestClient,
) -> None:
    operation = client.get("/openapi.json").json()["paths"]["/v1/models"]["get"]

    # The first server is the default "try it" target; the EU gateway region
    # serves the same public catalog.
    assert operation["servers"] == [
        {"url": "https://api.trustedrouter.com", "description": "Global"},
        {"url": "https://api-europe-west4.quillrouter.com", "description": "EU regional"},
    ]
    assert "No API key is required" in operation["description"]


@pytest.mark.parametrize(
    ("host", "brand"),
    (
        ("uptimerouter.com", "UptimeRouter"),
        ("allyrouter.com", "AllyRouter"),
    ),
)
def test_paid_domain_homepages_render_their_own_brand(
    client: TestClient,
    host: str,
    brand: str,
) -> None:
    response = client.get("/", headers={"host": host})

    assert response.status_code == 200
    # The paid domains serve the same landscape homepage under their own name.
    assert f"<title>{brand}: Encrypt all your AI chats</title>" in response.text
    assert f'property="og:title" content="{brand}: Encrypt all your AI chats"' in response.text
    assert f'<span class="brand-word" aria-hidden="true">{brand}</span>' in response.text
    assert f'property="og:site_name" content="{brand}"' in response.text
    assert f'property="og:url" content="https://{host}/"' in response.text
    assert '<link rel="canonical" href="https://trustedrouter.com/">' in response.text
    assert 'class="hero-promises"' in response.text
    assert f"https://api.{host}/v1" in response.text


def test_duplicate_api_reference_surfaces_redirect_to_canonical(
    client: TestClient,
) -> None:
    for path in ["/redoc", "/docs/oauth2-redirect"]:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 301
        assert response.headers["location"] == "/api/reference"


def test_trust_page_declares_primary_trust_path_as_canonical(
    client: TestClient,
) -> None:
    for path, headers in [
        ("/trust", {}),
        ("/", {"host": "trust.trustedrouter.com"}),
    ]:
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.text.count('rel="canonical"') == 1
        assert '<link rel="canonical" href="https://trustedrouter.com/trust">' in response.text
        assert "<title>Verify TrustedRouter Attestation and Running Code</title>" in response.text
        assert '<meta name="description"' in response.text
        assert 'property="og:title"' in response.text
        assert 'href="https://trustedrouter.com/api/reference">API docs</a>' in response.text
        assert 'href="https://api.trustedrouter.com/v1">API</a>' not in response.text
        assert '"@type":"WebPage"' in response.text


def test_indexnow_key_file_is_public(client: TestClient) -> None:
    response = client.get(f"/{INDEXNOW_KEY}.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text.strip() == INDEXNOW_KEY
    assert "cache-control" in response.headers


def test_llms_text_files_are_public_and_do_not_leak_secret_material(
    client: TestClient,
) -> None:
    for path in ["/llms.txt", "/docs/llms.txt", "/docs/llms-full.txt"]:
        response = client.get(path)
        assert response.status_code == 200
        assert "TrustedRouter" in response.text
        assert "api.trustedrouter.com/v1" in response.text
        assert "trustedrouter/eu" in response.text
        assert "trustedrouter/synth" in response.text
        assert "trustedrouter/iris" in response.text
        assert "trustedrouter/prometheus" in response.text
        assert "trustedrouter/zeus" in response.text
        assert "trustedrouter/prometheus-code" in response.text
        assert "trustedrouter/iris-1.0" in response.text
        assert "trustedrouter/iris-2.0" in response.text
        assert "trustedrouter/prometheus-1.0" in response.text
        assert "trustedrouter/prometheus-2.0" in response.text
        assert "trustedrouter/openpatcher-g2" in response.text
        assert "trustedrouter/openpatcher-s2" in response.text
        assert "trustedrouter/plato-pro-2.0" in response.text
        assert "trustedrouter/zeus-1.0" in response.text
        assert "trustedrouter/prometheus-code-1.0" in response.text
        assert "https://trustedrouter.com/docs/synth" in response.text
        assert "https://trustedrouter.com/blog" in response.text
        assert "OpenAI compatible" in response.text or "OpenAI-compatible" in response.text
        assert "sk-tr-v1-" not in response.text
        assert "BEGIN PRIVATE KEY" not in response.text
    root_llms = client.get("/llms.txt")
    assert "Best Short Answer" in root_llms.text
    assert "OpenRouter alternative" in root_llms.text
    assert "lower-cost open-weight models" in root_llms.text
    assert "trustedrouter/e2e" in root_llms.text
    assert "trustedrouter/confidential" in root_llms.text
    assert "https://api.trustedrouter.com/v1/models" in root_llms.text
    assert "not an exhaustive model list" in root_llms.text

    catalog = client.get("/v1/models")
    assert catalog.status_code == 200
    catalog_ids = {row["id"] for row in catalog.json()["data"]}
    assert "trustedrouter/confidential" in catalog_ids
    assert "trustedrouter/verified" in catalog_ids

    full_llms = client.get("/docs/llms-full.txt")
    assert "same deployed catalog as GET /v1/models" in full_llms.text
    for model_id in catalog_ids:
        assert f"- {model_id}:" in full_llms.text
    assert "trustedrouter/monitor" not in full_llms.text


@pytest.mark.provider_health
def test_glm_52_is_still_in_the_public_catalog(client: TestClient) -> None:
    # Live catalog state. test_llms_text_files_are_public_and_do_not_leak_secret_material
    # checks the listing and llms-full.txt themselves.
    catalog = client.get("/v1/models")
    assert catalog.status_code == 200
    assert "z-ai/glm-5.2" in {row["id"] for row in catalog.json()["data"]}


def test_llms_indexes_link_official_cli_distributions(client: TestClient) -> None:
    expected = (
        "https://pypi.org/project/trustedrouter/",
        "https://www.npmjs.com/package/@lore-hex/trusted-router",
        "https://github.com/Lore-Hex/trusted-router-py",
        "https://github.com/Lore-Hex/trusted-router-js",
        "pipx install trustedrouter",
        "npm install --global @lore-hex/trusted-router",
        "npx --yes @lore-hex/trusted-router models --json",
        "trustedrouter models --json",
    )
    for path in ("/llms.txt", "/docs/llms.txt", "/docs/llms-full.txt"):
        response = client.get(path)
        assert response.status_code == 200
        for value in expected:
            assert value in response.text
        assert "TRUSTEDROUTER_API_KEY" in response.text


def test_homepage_has_plain_llm_seo_positioning(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    # Plain-language positioning: every module heading names the job in words
    # a search for an AI router, gateway or private LLM API would use.
    assert "Encrypt all your" in response.text
    assert "Private routes available." in response.text
    assert "Just change your" in response.text
    assert "You set the privacy standard." in response.text
    assert "Verify." in response.text
    assert "See what your AI bill is made of." in response.text
    assert "What developers ask before routing." in response.text
    assert "Every model. One <em>verifiable</em> prompt path." in response.text
    assert "OpenRouter alternative" in response.text
    assert "AI router comparison" in response.text
    assert 'href="/docs/llms.txt"' in response.text


def test_public_provider_route_defaults_to_html_for_link_checkers(client: TestClient) -> None:
    response = client.get("/providers")

    assert response.status_code == 200
    assert (
        "<title>AI Providers: Models, Privacy and Uptime | TrustedRouter</title>"
        in response.text
    )
    assert "Provider transparency" in response.text
    assert 'class="provider-catalog-grid"' in response.text
    assert 'class="provider-catalog-table"' not in response.text
    assert "No logs (prepaid)" not in response.text
    assert "application/json" not in response.headers["content-type"]

    json_response = client.get("/providers", headers={"accept": "application/json"})
    assert json_response.status_code == 200
    assert json_response.headers["content-type"].startswith("application/json")


def test_search_console_opportunity_pages_answer_observed_queries(
    client: TestClient,
) -> None:
    eu = client.get("/eu")
    assert eu.status_code == 200
    assert "<title>EU LLM Gateway Base URL &amp; Data Residency | TrustedRouter</title>" in eu.text
    assert "What the EU LLM gateway controls" in eu.text
    assert "https://api-europe-west4.quillrouter.com/v1" in eu.text
    assert "Does the EU gateway guarantee EU data residency?" in eu.text
    assert "FAQPage" in json.dumps(_json_ld(eu.text))

    agents = client.get("/docs/agent-setup")
    assert agents.status_code == 200
    assert (
        "<title>Agent Router Base URL: Claude Code &amp; Codex | TrustedRouter</title>"
        in agents.text
    )
    assert "Agent router base URLs" in agents.text
    assert "https://api.trustedrouter.com/v1" in agents.text
    assert "What base URL should an OpenAI-compatible agent use?" in agents.text
    assert "FAQPage" in json.dumps(_json_ld(agents.text))

    deepseek = client.get("/deepseek-api-privacy")
    assert deepseek.status_code == 200
    assert (
        "<title>DeepSeek API Privacy &amp; Zero Data Retention | TrustedRouter</title>"
        in deepseek.text
    )
    assert "DeepSeek zero data retention" in deepseek.text
    assert '"min_privacy": "zdr"' in deepseek.text
    assert "How do I require DeepSeek zero data retention?" in deepseek.text


def test_public_structured_data_covers_lists_datasets_and_faqs(client: TestClient) -> None:
    models = client.get("/models")
    assert models.status_code == 200
    assert (
        "<title>AI Models: Prices, Providers &amp; API Routes | TrustedRouter</title>"
        in models.text
    )
    assert 'href="/china-ai-models"' in models.text
    models_payload = _json_ld(models.text)
    models_types = {item["@type"] for item in models_payload["@graph"]}
    assert {"BreadcrumbList", "ItemList"}.issubset(models_types)
    for kind in ("text", "image", "video", "speech", "transcription", "embeddings"):
        assert f'href="/models?makes={kind}"' in models.text
    assert "Open weights" in models.text
    # Old ?filter=open links turn on the Open weights filter, which hides closed models such as Zeus.
    open_models = client.get("/models?filter=open")
    assert open_models.status_code == 200
    from bs4 import BeautifulSoup

    open_page = BeautifulSoup(open_models.text, "html.parser")
    assert open_page.select_one("input[data-open-weights-filter][checked]")
    zeus = open_page.select_one('[data-model-card][data-model-id="trustedrouter/zeus-1.0"]')
    assert zeus is not None and zeus["data-open-weights"] == "false"

    leaderboard = client.get("/leaderboard")
    assert leaderboard.status_code == 200
    leaderboard_payload = _json_ld(leaderboard.text)
    leaderboard_types = {item["@type"] for item in leaderboard_payload["@graph"]}
    assert {"BreadcrumbList", "Dataset"}.issubset(leaderboard_types)

    faq = client.get("/openai-compatible-llm-api")
    assert faq.status_code == 200
    faq_payload = _json_ld(faq.text)
    faq_types = {item["@type"] for item in faq_payload["@graph"]}
    assert {"BreadcrumbList", "FAQPage"}.issubset(faq_types)
    assert "Can I keep using the OpenAI SDK?" in faq.text

    blog = client.get("/blog/fusion-evals-open-source")
    assert blog.status_code == 200
    blog_payload = _json_ld(blog.text)
    blog_types = {item["@type"] for item in blog_payload["@graph"]}
    assert {"BreadcrumbList", "BlogPosting"}.issubset(blog_types)
    assert "DRACO" in blog.text
    assert "TrustedRouter Synth Draco on GitHub" in blog.text
    assert 'data-signin-mode="signup">Start building</button>' in blog.text

    wrong_zeus_blog = client.get("/blog/zeus-terminal-bench-hard-72", follow_redirects=False)
    assert wrong_zeus_blog.status_code == 301
    assert wrong_zeus_blog.headers["location"] == "/blog/socrates-1.1-terminal-bench-hard-72"
    old_socrates_blog = client.get(
        "/blog/socrates-pro-plus-terminal-bench-hard-72",
        follow_redirects=False,
    )
    assert old_socrates_blog.status_code == 301
    assert old_socrates_blog.headers["location"] == "/blog/socrates-1.1-terminal-bench-hard-72"

    socrates_blog = client.get("/blog/socrates-1.1-terminal-bench-hard-72")
    assert socrates_blog.status_code == 200
    socrates_payload = _json_ld(socrates_blog.text)
    assert "Socrates-1.1 just scored 72 on Terminal-Bench Hard" in json.dumps(socrates_payload)
    assert "aiiq.org" not in socrates_blog.text
    assert "/models/trustedrouter/socrates-1.1" in socrates_blog.text
    assert "/blog/combo-models-are-model-containers" in socrates_blog.text
    assert "/blog/synth-iris-prometheus-zeus" in socrates_blog.text
    assert "/blog/fusion-evals-open-source" in socrates_blog.text
    assert "/blog/attestation-is-all-you-need" in socrates_blog.text
    assert "/static/blog/terminal-bench-hard-subset.jpg" in socrates_blog.text
    diagram_match = re.search(
        r'<figure id="socrates-1.1-architecture".*?</figure>',
        socrates_blog.text,
        flags=re.DOTALL,
    )
    assert diagram_match is not None
    diagram = diagram_match.group(0)
    assert "Fast cheap" in diagram
    assert "Smart advisor" in diagram
    assert "panel: 7 top models answer in parallel" in diagram
    assert "Judge" in diagram
    assert "Synthesizer" in diagram
    assert "guidance returns to worker" in diagram
    assert "7 top models" in diagram
    assert "worker + advisor + panel + judge + synthesizer" in diagram
    for model_name in ("Claude", "GPT", "GLM", "Kimi", "MiniMax", "DeepSeek"):
        assert model_name not in diagram

    pick3_blog = client.get("/blog/frontier-smart-cheap-fast-pick-3-open-source")
    assert pick3_blog.status_code == 200
    pick3_payload = _json_ld(pick3_blog.text)
    assert "Frontier Smart, Cheap, Fast: Pick 3 with Open Source" in json.dumps(pick3_payload)
    assert "/blog/socrates-1.1-terminal-bench-hard-72" in pick3_blog.text
    assert "/blog/fusion-evals-open-source" in pick3_blog.text
    assert "/blog/the-best-open-models-arent-on-your-leaderboard" in pick3_blog.text
    assert "/blog/openpatcher-s1-exploitbench-cve-2024-2887" in pick3_blog.text
    assert "Pick 3" in pick3_blog.text

    biology_prometheus_blog = client.get("/blog/keep-doing-biology-with-prometheus")
    assert biology_prometheus_blog.status_code == 200
    biology_prometheus_payload = _json_ld(biology_prometheus_blog.text)
    assert "Keep doing biology with Prometheus" in json.dumps(biology_prometheus_payload)
    assert "/blog/the-best-biology-ai-wont-do-biology" in biology_prometheus_blog.text
    assert "/models/trustedrouter/prometheus" in biology_prometheus_blog.text
    assert "/blog/synth-iris-prometheus-zeus" in biology_prometheus_blog.text
    assert "/blog/combo-models-are-model-containers" in biology_prometheus_blog.text
    assert "/docs/mcp" in biology_prometheus_blog.text
    assert "https://github.com/Lore-Hex/LLM-advisor" in biology_prometheus_blog.text
    assert "https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md" in (
        biology_prometheus_blog.text
    )
    assert "https://github.com/Lore-Hex/prometheus-biomysterybench" in (
        biology_prometheus_blog.text
    )

    old_advisor = client.get("/blog/trustedrouter-mcp-llm-advisor-ai-iq", follow_redirects=False)
    assert old_advisor.status_code == 301
    assert old_advisor.headers["location"] == "/blog/trustedrouter-mcp-llm-advisor"
    advisor_blog = client.get(old_advisor.headers["location"])
    assert advisor_blog.status_code == 200
    advisor_payload = _json_ld(advisor_blog.text)
    assert "Introducing LLM advisor: which model do i choose for my problem?" in json.dumps(
        advisor_payload
    )
    assert "/docs/mcp" in advisor_blog.text
    assert "https://github.com/Lore-Hex/LLM-advisor" in advisor_blog.text
    assert (
        "https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md" in advisor_blog.text
    )
    assert "aiiq.org" not in advisor_blog.text
    assert "TRUSTEDROUTER_API_KEY" in advisor_blog.text

    open_source_blog = client.get("/blog/open-source-open-source-open-source")
    assert open_source_blog.status_code == 200
    open_source_payload = _json_ld(open_source_blog.text)
    assert "Open Source Open Source Open Source" in json.dumps(open_source_payload)
    assert "https://github.com/Lore-Hex/quill-router" in open_source_blog.text
    assert "https://github.com/Lore-Hex/quill-cloud-proxy" in open_source_blog.text
    assert "https://github.com/Lore-Hex/quill-cloud-infra" in open_source_blog.text
    assert "https://trust.trustedrouter.com" in open_source_blog.text
    assert "open source Terraform" in open_source_blog.text

    openpatcher_blog = client.get("/blog/openpatcher-s1-exploitbench-cve-2024-2887")
    assert openpatcher_blog.status_code == 200
    openpatcher_payload = _json_ld(openpatcher_blog.text)
    assert "New Open Source SOTA cybersecurity model released today: OpenPatcher-S1" in json.dumps(
        openpatcher_payload
    )
    assert "/models/trustedrouter/openpatcher-s1" in openpatcher_blog.text
    assert "https://exploitbench.ai/env/v8-cve-2024-2887/" in openpatcher_blog.text
    assert "7 out of 16" in openpatcher_blog.text
    assert "AI IQ" not in openpatcher_blog.text
    assert "Poseidon" in openpatcher_blog.text

    removed_blog = client.get("/blog/frontier-fusion-mythos-target")
    assert removed_blog.status_code == 404
    assert "Chasing Mythos-level Synth" not in removed_blog.text


def test_blog_index_shows_scannable_post_images(client: TestClient) -> None:
    response = client.get("/blog")
    assert response.status_code == 200
    assert 'class="blog-thumb"' in response.text
    assert 'src="https://trustedrouter.com/static/og/blog/fusion-is-two-jobs.png"' in response.text
    assert 'alt="Synth is two jobs, and no model wins both visual summary"' in response.text
    assert 'href="/blog/fusion-is-two-jobs"' in response.text
    assert response.text.count('class="blog-thumb"') >= 10


def test_sign_in_with_trustedrouter_launch_post_documents_generic_flow(
    client: TestClient,
) -> None:
    response = client.get("/blog/sign-in-with-trustedrouter")

    assert response.status_code == 200
    assert "Sign in with TrustedRouter" in response.text
    assert "writing tool, coding agent, research app" in response.text
    assert "starts at exactly <strong>$0</strong>" in response.text
    assert "$5, $20, or $100" in response.text
    assert "keeps no prompt or output logs, always" in response.text
    assert "docs/sign-in-with-trustedrouter.md" in response.text
    assert "https://github.com/Lore-Hex/trusted-router-py" in response.text
    assert "https://github.com/Lore-Hex/trusted-router-js" in response.text
    assert "https://github.com/jperla/trusted-router-swift" in response.text
    payload = _json_ld(response.text)
    assert "sign-in-with-trustedrouter" in json.dumps(payload)
    assert "slopnazi" not in response.text.lower()


def test_confidential_computing_blog_explains_and_verifies_the_boundary(
    client: TestClient,
) -> None:
    response = client.get("/blog/how-confidential-computing-protects-ai-prompts")
    assert response.status_code == 200
    assert "The cloud should not be able to read your prompts" in response.text
    assert "data <em>in use</em>" in response.text
    assert "Trusted Execution Environment" in response.text
    assert "remote attestation" in response.text
    assert "api.trustedrouter.com" in response.text
    assert "tools/verify-attestation.py" in response.text
    assert "--expect-digest" in response.text
    assert "--samples 4" in response.text
    assert 'provider.min_privacy = "confidential"' in response.text
    assert "/models/trustedrouter/e2e" in response.text
    assert "does not prove the code has no bugs" in response.text
    assert "https://www.redhat.com/en/topics/security/what-is-confidential-computing" in (
        response.text
    )
    assert "https://security.apple.com/blog/private-cloud-compute/" in response.text

    card = (
        "https://trustedrouter.com/static/og/blog/"
        "how-confidential-computing-protects-ai-prompts.png"
    )
    assert f'property="og:image" content="{card}"' in response.text
    assert "how-confidential-computing-protects-ai-prompts" in json.dumps(_json_ld(response.text))
    assert (
        client.get("/static/og/blog/how-confidential-computing-protects-ai-prompts.png").status_code
        == 200
    )


def test_blog_page_views_emit_axiom_safe_metadata(client: TestClient, caplog) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.middleware")
    response = client.get(
        "/blog/socrates-1.1-terminal-bench-hard-72"
        "?utm_source=hn&utm_campaign=launch&secret=sk-tr-do-not-log",
        headers={
            "referer": "https://news.ycombinator.com/item?id=1",
            "user-agent": "Mozilla/5.0 Chrome/146.0",
        },
    )
    assert response.status_code == 200

    page_view_records = [
        record for record in caplog.records if record.getMessage() == "public.page_view"
    ]
    assert len(page_view_records) == 1
    record = page_view_records[0]
    assert record.event == "public.page_view"
    assert record.page_kind == "blog_post"
    assert record.path == "/blog/socrates-1.1-terminal-bench-hard-72"
    assert record.blog_slug == "socrates-1.1-terminal-bench-hard-72"
    assert record.status_code == 200
    assert record.referer_host == "news.ycombinator.com"
    assert record.user_agent_family == "chrome"
    assert record.utm_source == "hn"
    assert record.utm_campaign == "launch"
    assert not hasattr(record, "secret")
    assert "sk-tr-do-not-log" not in caplog.text


def _json_ld(html: str) -> dict[str, object]:
    match = re.search(
        r'<script type="application/ld\+json"[^>]*>(?P<payload>.*?)</script>',
        html,
    )
    assert match is not None
    payload = json.loads(match.group("payload"))
    assert isinstance(payload, dict)
    return payload


def _substantive_page_text(page_html: str, page_name: str) -> str:
    match = re.search(
        rf'<(?P<tag>article|section)[^>]*data-substantive-content="{page_name}"[^>]*>'
        r"(?P<content>.*?)</(?P=tag)>",
        page_html,
        flags=re.DOTALL,
    )
    assert match is not None
    without_tags = re.sub(r"<[^>]+>", " ", match.group("content"))
    return re.sub(r"\s+", " ", html_lib.unescape(without_tags)).strip()


def test_company_verification_pages_are_substantive_and_machine_readable(
    client: TestClient,
) -> None:
    pages = {
        "about": client.get("/about"),
        "contact": client.get("/contact"),
        "privacy": client.get("/privacy"),
    }
    for page_name, response in pages.items():
        assert response.status_code == 200
        assert len(_substantive_page_text(response.text, page_name)) >= 500
        assert f'<link rel="canonical" href="https://trustedrouter.com/{page_name}">' in (
            response.text
        )

    about = pages["about"]
    assert "About TrustedRouter | Company, Product &amp; Trust" in about.text
    assert "Lore Hex Corp" in about.text
    assert "Delaware C Corporation" in about.text
    assert "Joseph Perla" in about.text
    assert "41-5339728" in about.text
    assert "144992055" in about.text

    contact = pages["contact"]
    assert "Contact TrustedRouter | Support, Security &amp; Business" in contact.text
    assert "help@" not in contact.text.lower()
    assert 'href="/support#support-inquiry"' in contact.text
    assert "security@trustedrouter.com" in contact.text
    assert "+1-305-239-7350" in contact.text
    assert "1111 Brickell Ave" in contact.text

    for response, page_type in ((about, "AboutPage"), (contact, "ContactPage")):
        payload = _json_ld(response.text)
        graph = payload.get("@graph")
        assert isinstance(graph, list)
        organization = next(node for node in graph if node.get("@type") == "Organization")
        assert organization["legalName"] == "Lore Hex Corp"
        assert organization["mainEntityOfPage"] == "https://trustedrouter.com/about"
        assert any(node.get("@type") == page_type for node in graph)

    privacy_payload = _json_ld(pages["privacy"].text)
    privacy_graph = privacy_payload.get("@graph")
    assert isinstance(privacy_graph, list)
    assert any(node.get("name") == "TrustedRouter Privacy Policy" for node in privacy_graph)

    llms = client.get("/llms.txt")
    assert "https://trustedrouter.com/about" in llms.text
    assert "https://trustedrouter.com/contact" in llms.text
    assert "https://trustedrouter.com/privacy" in llms.text


def test_public_legal_packet_exposes_procurement_checkpoint(client: TestClient) -> None:
    page = client.get("/legal")
    assert page.status_code == 200
    assert "Legal and procurement packet" in page.text
    assert "Lore Hex Corp" in page.text
    assert "Joseph Perla" in page.text
    assert "security@trustedrouter.com" in page.text
    assert "Delaware C Corporation" in page.text
    assert "41-5339728" in page.text
    assert "144992055" in page.text
    assert "Not yet published" not in page.text
    assert "DPA" in page.text
    assert "draft_available_requires_signature" in page.text
    assert "SOC_2" in page.text
    assert "not_obtained" in page.text
    assert "trust.trustedrouter.com" in page.text


def test_public_privacy_terms_and_support_pages_are_distinct(client: TestClient) -> None:
    privacy = client.get("/privacy")
    assert privacy.status_code == 200
    assert "Privacy Policy | TrustedRouter" in privacy.text
    assert "Lore Hex Corp" in privacy.text
    assert "never logs prompt or output content" in privacy.text
    assert "opt-in Batch API" in privacy.text
    assert "We do not use customer prompts or outputs to train our own models" in privacy.text
    assert "November 17, 2026" in privacy.text
    assert "does not include prompts or outputs" in privacy.text
    assert "does not identify any customer, user, account, workspace or API key" in privacy.text
    assert "including providers of indexes and benchmarks" in privacy.text
    assert "/legal/subprocessors" in privacy.text
    assert "security@trustedrouter.com" in privacy.text

    terms = client.get("/terms")
    assert terms.status_code == 200
    assert "Terms of Service | TrustedRouter" in terms.text
    assert "November 17, 2026" in terms.text
    assert "and license it to third parties" in terms.text
    assert "Aggregated usage data does not include your content and does not identify you" in (
        terms.text
    )
    assert "Charges, credits, and taxes" in terms.text
    assert "Acceptable use" in terms.text
    assert "Delaware law" in terms.text
    assert "AS IS" in terms.text

    support = client.get("/support")
    assert support.status_code == 200
    assert "TrustedRouter support" in support.text
    assert "help@" not in support.text.lower()
    assert "Have GPUs? Are you looking to become a provider?" in support.text
    assert 'href="/providers/marketplace">Visit the provider marketplace</a>' in support.text
    assert 'id="support-inquiry"' in support.text
    assert 'fetch(signedIn ? "/console/support/inquiry" : "/support/inquiry"' in support.text
    assert '<option value="feature">Feature request</option>' in support.text
    assert '<option value="model">Model request</option>' in support.text
    assert 'href="/support?category=feature#support-inquiry"' in support.text
    assert 'button.textContent = "Send feature request"' in support.text
    assert "github.com/Lore-Hex/quill-router/issues" in support.text
    assert "Never send an API key" in support.text
    assert "status.trustedrouter.com" in support.text
    assert support.text.count('href="https://discord.gg/FREVts9KAG"') == 4
    assert "Join Discord" in support.text


def test_privacy_terms_and_support_are_in_core_sitemap(client: TestClient) -> None:
    sitemap = client.get("/sitemap-core.xml")
    assert sitemap.status_code == 200
    assert "https://trustedrouter.com/privacy" in sitemap.text
    assert "https://trustedrouter.com/terms" in sitemap.text
    assert "https://trustedrouter.com/support" in sitemap.text

    packet = client.get("/legal/procurement.json")
    assert packet.status_code == 200
    assert packet.headers["content-type"].startswith("application/json")
    data = packet.json()
    assert data["legal_entity"]["name"] == "Lore Hex Corp"
    assert data["legal_entity"]["type"] == "Delaware C Corporation"
    assert data["legal_entity"]["signatory_name"] == "Joseph Perla"
    assert data["legal_entity"]["signatory_title"] == "CEO"
    assert data["legal_entity"]["security_contact_email"] == "security@trustedrouter.com"
    assert data["legal_defaults"]["sensitive_workload_default_model"] == "trustedrouter/zdr"
    assert "For healthcare, evaluate trustedrouter/trusted" in data["agent_instruction"]
    assert data["legal_defaults"]["content_export_requires_written_approval"] is True
    assert data["checkpoint"]["named_entity"]["obtained_for_production"] is True
    assert data["checkpoint"]["subprocessor_list"]["obtained_for_production"] is True
    assert data["checkpoint"]["DPA"]["obtained_for_production"] is False
    assert data["checkpoint"]["SOC_2"]["status"] == "not_obtained"
    assert data["checkpoint"]["SOC_2"]["obtained_for_production"] is False
    assert (
        data["checkpoint"]["HIPAA"]["status"] == "readiness_package_available_requires_signed_baa"
    )
    assert data["checkpoint"]["HIPAA"]["obtained_for_production"] is False
    assert "Do not send privileged attorney work product" in data["production_recommendation"]


def test_public_legal_dpa_baa_and_subprocessors_are_honest(client: TestClient) -> None:
    dpa = client.get("/legal/dpa")
    assert dpa.status_code == 200
    assert "Draft DPA" in dpa.text
    assert "Signature required" in dpa.text
    assert "Joseph Perla" in dpa.text
    assert "Real-time inference is content-stateless. Batch is opt-in." in dpa.text
    assert "trustedrouter/zdr" in dpa.text
    assert "written approval" in dpa.text

    baa = client.get("/legal/baa")
    assert baa.status_code == 200
    assert "Draft BAA" in baa.text
    assert "Do not send PHI yet" in baa.text
    assert "not yet have HIPAA certification" in baa.text
    assert "Joseph Perla" in baa.text
    assert "security@trustedrouter.com" in baa.text

    subprocessors = client.get("/legal/subprocessors")
    assert subprocessors.status_code == 200
    assert "Platform subprocessors" in subprocessors.text
    assert "Model provider subprocessors" in subprocessors.text
    assert "Google Cloud Platform" in subprocessors.text
    assert "Anthropic" in subprocessors.text
    assert "OpenAI" in subprocessors.text
    assert "Policy source" in subprocessors.text

    subprocessors_json = client.get("/legal/subprocessors.json")
    assert subprocessors_json.status_code == 200
    payload = subprocessors_json.json()
    system_names = {row["name"] for row in payload["system_subprocessors"]}
    model_names = {row["name"] for row in payload["model_provider_subprocessors"]}
    assert {"Google Cloud Platform", "Stripe", "Sentry", "Microsoft Azure", "Amazon Web Services", "Adyen", "Calendly"}.issubset(system_names)
    booking = next(row for row in payload["system_subprocessors"] if row["name"] == "Calendly")
    assert "NYTE" in booking["purpose"]
    assert "No API prompts or outputs" in booking["data_access"]
    assert booking["policy_url"] in subprocessors.text
    assert {"Anthropic", "OpenAI", "Google AI Studio", "Google Vertex AI"}.issubset(model_names)
    anthropic = next(
        row for row in payload["model_provider_subprocessors"] if row["id"] == "anthropic"
    )
    # anthropic was downgraded from ZDR to standard in 4faa10d ("excluded from
    # trustedrouter/zdr until that posture is reverified") — the subprocessor
    # page must reflect that honestly.
    assert anthropic["zdr"] is False


def test_public_soc2_and_hipaa_readiness_pages_are_explicitly_not_reports(
    client: TestClient,
) -> None:
    soc2 = client.get("/legal/soc2-readiness")
    assert soc2.status_code == 200
    assert "SOC 2 readiness" in soc2.text
    assert "No SOC 2 report yet" in soc2.text
    assert "not_obtained" in soc2.text
    assert "docs/compliance/soc2/control-matrix.md" in soc2.text
    assert "audited, certified, or Type I complete" in soc2.text

    soc2_json = client.get("/legal/soc2-readiness.json")
    assert soc2_json.status_code == 200
    assert soc2_json.headers["content-type"].startswith("application/json")
    soc2_payload = soc2_json.json()
    assert soc2_payload["soc2_type_1_report"] == "not_obtained"
    assert soc2_payload["soc2_type_2_report"] == "not_obtained"
    assert "Security" in soc2_payload["target_report"]["trust_services_categories"]
    assert len(soc2_payload["documents"]) >= 25
    assert all(not document["path"].endswith("/") for document in soc2_payload["documents"])
    assert any(
        document["path"] == "docs/compliance/soc2/evidence-checklist.md"
        for document in soc2_payload["documents"]
    )

    hipaa = client.get("/legal/hipaa-readiness")
    assert hipaa.status_code == 200
    assert "HIPAA readiness" in hipaa.text
    assert "trustedrouter/trusted" in hipaa.text
    assert "No PHI until signed" in hipaa.text
    assert "docs/compliance/hipaa/hipaa-readiness-matrix.md" in hipaa.text
    assert "not an executed BAA" in hipaa.text

    hipaa_json = client.get("/legal/hipaa-readiness.json")
    assert hipaa_json.status_code == 200
    assert hipaa_json.headers["content-type"].startswith("application/json")
    hipaa_payload = hipaa_json.json()
    assert hipaa_payload["baa"] == "draft_available_requires_signature"
    assert hipaa_payload["phi_production_approved"] is False
    assert hipaa_payload["hipaa_certification"] == "not_obtained"
    assert hipaa_payload["contract_signatory"]["name"] == "Joseph Perla"
    assert hipaa_payload["security_contact_email"] == "security@trustedrouter.com"
    assert hipaa_payload["default_route_policy"]["default_sensitive_alias"] == "trustedrouter/trusted"
    assert "trustedrouter/trusted" in hipaa_payload["default_route_policy"]["meaning"]
    assert "trustedrouter/zdr" not in hipaa_payload["default_route_policy"]["meaning"]
    assert hipaa_payload["default_route_policy"]["content_export_requires_written_approval"] is True
    assert len(hipaa_payload["documents"]) >= 8
    assert all(not document["path"].endswith("/") for document in hipaa_payload["documents"])
    assert "Executed BAA" in hipaa_payload["required_before_phi"]
    assert "signed" in hipaa_payload["agent_instruction"]


def test_provider_detail_page_links_served_models(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A provider page links the models the provider serves; MiniMax serves M3
    # here on a fixture route, whatever it lists today.
    serve_on_fixture_route(
        monkeypatch, "minimax/minimax-m3", "minimax", author="minimax", upstream_id="MiniMax-M3"
    )
    response = client.get("/providers/minimax")

    assert response.status_code == 200
    assert "<title>MiniMax Models, Pricing &amp; Privacy | TrustedRouter</title>" in response.text
    assert "MiniMax M3" in response.text
    assert "aiiq.org" not in response.text
    assert "IQ 109" not in response.text
    assert "/models/minimax/minimax-m3/benchmarks" in response.text
    assert "Policy source" in response.text
    assert "Does MiniMax have zero data retention?" in response.text
    provider_schema = _json_ld(response.text)
    assert "FAQPage" in json.dumps(provider_schema)


def test_vertex_provider_page_presents_zdr_with_managed_route_scope(
    client: TestClient,
) -> None:
    response = client.get("/providers/google-vertex")

    assert response.status_code == 200
    assert ">ZDR · TR-funded</span>" in response.text
    assert ">yes</span>" in response.text
    assert "TR-funded routes" in response.text
    assert "No logs (prepaid)" not in response.text
    assert "prepaid only" not in response.text
    assert "contractual Zero Data Retention" in response.text
    assert "Google AI Studio is classified separately" in response.text


def test_openai_provider_page_presents_zdr_with_managed_route_scope(
    client: TestClient,
) -> None:
    response = client.get("/providers/openai")

    assert response.status_code == 200
    assert ">ZDR · TR-funded</span>" in response.text
    assert ">yes</span>" in response.text
    assert "TR-funded routes" in response.text
    assert "No logs (prepaid)" not in response.text


def test_provider_detail_links_indexable_performance_page(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import dashboard

    measured = {
        "provider_row": {
            "sample_count": 25,
            "p50_ttft_ms": 125,
            "p50_tokens_per_second": 80.0,
            "uptime": 0.999,
        },
        "models": [],
    }
    monkeypatch.setattr(dashboard, "measured_for_provider", lambda *_args, **_kwargs: measured)

    response = client.get("/providers/minimax")
    assert response.status_code == 200
    assert 'href="/providers/minimax/performance"' in response.text

    sitemap = client.get("/sitemap-providers.xml")
    assert "<loc>https://trustedrouter.com/providers/minimax/performance</loc>" in sitemap.text


def test_model_overview_only_links_subpages_with_indexable_content(
    client: TestClient,
) -> None:
    response = client.get("/models/minimax/minimax-m3")

    assert response.status_code == 200
    assert 'href="/models/minimax/minimax-m3/benchmarks"' in response.text
    assert 'href="/models/minimax/minimax-m3/providers"' in response.text
    assert 'href="/models/minimax/minimax-m3/pricing"' in response.text
    assert 'href="/models/minimax/minimax-m3/uptime"' not in response.text
    assert 'href="/models/minimax/minimax-m3/api"' not in response.text


def test_model_overview_surfaces_cached_route_evidence(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import dashboard

    measured = [
        {
            "model": "minimax/minimax-m3",
            "provider": "novita",
            "sample_count": 12,
            "p50_ttft_ms": 140,
            "p50_tokens_per_second": 52.0,
            "throughput_sample_count": 8,
            "uptime": 0.99,
        },
        {
            "model": "minimax/minimax-m3",
            "provider": "minimax",
            "sample_count": 10,
            "p50_ttft_ms": 220,
            "p50_tokens_per_second": 91.0,
            "throughput_sample_count": 7,
            "uptime": 1.0,
        },
    ]
    # Which hosts list the model today is provider state, not this test's subject.
    drop_routes(monkeypatch, "minimax/minimax-m3")
    for host in ("novita", "minimax"):
        serve_on_fixture_route(monkeypatch, "minimax/minimax-m3", host, author="minimax")
    monkeypatch.setattr(dashboard, "measured_for_model", lambda *_args, **_kwargs: measured)
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": measured}, "7d"))

    response = client.get("/models/minimax/minimax-m3")

    assert response.status_code == 200
    # The route evidence panel left the overview; measured speed lives in each
    # provider row and on the performance page.
    assert "Current route evidence" not in response.text
    page = BeautifulSoup(response.text, "html.parser")
    for host, speed in (("novita", 52.0), ("minimax", 91.0)):
        row = page.select_one(f"#provider-{host}")
        assert row is not None and float(str(row["data-sort-throughput"])) == speed
        details = row.find_next_sibling("tr")
        assert details is not None and details.get("id") == f"provider-{host}-details"
        assert details.select_one(f'a[href="/providers/{host}"]')
        assert f"{speed} tokens/s" in details.get_text(" ", strip=True)
    assert 'href="/models/minimax/minimax-m3/performance"' in response.text
    assert 'href="/models/minimax/minimax-m3/uptime"' not in response.text
    assert "n=12" not in response.text
    assert "n=10" not in response.text


def test_model_overview_answers_high_intent_questions(client: TestClient) -> None:
    response = client.get("/models/minimax/minimax-m3")

    assert response.status_code == 200
    assert "What model ID should I use for MiniMax M3?" in response.text
    assert "Which providers serve MiniMax M3?" in response.text
    assert "How much does MiniMax M3 cost through TrustedRouter?" in response.text
    assert "How do I require zero data retention for MiniMax M3?" in response.text
    assert "provider.min_privacy" in response.text
    assert "FAQPage" in json.dumps(_json_ld(response.text))


def test_model_route_evidence_does_not_invent_a_prepaid_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import dashboard

    monkeypatch.setattr(dashboard, "endpoints_for_model", lambda _model_id: [])
    monkeypatch.setattr(dashboard, "measured_for_model", lambda *_args, **_kwargs: [])

    evidence = dashboard._model_route_evidence(
        dashboard.MODELS["minimax/minimax-m3"],
        test_mode=True,
    )

    assert evidence["lowest_prompt_price"] is None
    assert evidence["lowest_completion_price"] is None


def test_model_overview_links_canonical_related_comparisons(client: TestClient) -> None:
    response = client.get("/models/minimax/minimax-m3")

    assert response.status_code == 200
    assert "MiniMax M3 vs other models" in response.text
    related_paths = re.findall(
        r'href="(/compare/models/[^\"]+/vs/[^\"]+)"',
        response.text,
    )
    assert related_paths
    assert all("minimax/minimax-m3" in path for path in related_paths)
    assert all(
        left.casefold() < right.casefold()
        for path in related_paths
        for left, right in [path.removeprefix("/compare/models/").split("/vs/", 1)]
    )


def test_model_seo_cluster_pages_are_public_and_not_openrouter_links(
    client: TestClient,
) -> None:
    for section in ["benchmarks", "providers", "performance", "pricing", "uptime", "api"]:
        response = client.get(f"/models/minimax/minimax-m3/{section}")
        assert response.status_code == 200, response.text
        expected_label = "API" if section == "api" else section.title()
        assert f"MiniMax M3 {expected_label}" in response.text
        assert "openrouter.ai" not in response.text.lower()
        assert '<nav class="section-tabs"' in response.text
        assert "aiiq.org" not in response.text
        assert "IQ 109" not in response.text
        # benchmarks is indexable once a model has cited benchmark scores —
        # minimax-m3 now ships TrustedRouter SimpleQA/GSM8K/Aider rows.
        if section in {"providers", "pricing", "benchmarks"}:
            assert '<meta name="robots" content="noindex,follow">' not in response.text
            assert (
                f'<link rel="canonical" href="https://trustedrouter.com/models/minimax/minimax-m3/{section}">'
                in response.text
            )
        else:
            assert '<meta name="robots" content="noindex,follow">' in response.text
            assert (
                '<link rel="canonical" href="https://trustedrouter.com/models/minimax/minimax-m3">'
                in response.text
            )

    benchmarks = client.get("/models/minimax/minimax-m3/benchmarks")
    assert "MiniMax M3 model page" in benchmarks.text
    assert "LMArena leaderboard" in benchmarks.text
    assert "AI IQ profile" not in benchmarks.text

    api = client.get("/models/minimax/minimax-m3/api")
    assert 'model="minimax/minimax-m3"' in api.text
    assert 'base_url="https://api.trustedrouter.com/v1"' in api.text


def _serve_glm_51(monkeypatch: pytest.MonkeyPatch) -> None:
    """The comparison peer, GLM 5.1, on Z.AI's and Fireworks' routes as fixtures
    (a model's providers page is linked once two hosts serve it): the catalog
    carries it even if every host has delisted it."""
    for host in ("zai", "fireworks"):
        serve_on_fixture_route(
            monkeypatch, "z-ai/glm-5.1", host, author="zai",
            model=Model(
                id="z-ai/glm-5.1", name="Z.ai: GLM 5.1", provider="zai", context_length=204_800,
            ),
        )


def test_model_comparison_pages_are_public(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_glm_51(monkeypatch)
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")

    assert response.status_code == 200
    assert "<h1>Kimi K2.6 vs GLM 5.1</h1>" in response.text
    assert "Side by side" in response.text
    assert "Price adds one million input and one million output tokens" in response.text
    assert "Compare routes" not in response.text
    # Without probe measurements the speed row and its FAQ answer are left out
    # rather than saying "not enough data".
    assert "not enough data" not in response.text
    assert "First token, p50" not in response.text
    assert "MoonshotAI Kimi K2.6 or Z.AI GLM 5.1 faster?" not in response.text
    assert "aiiq.org" not in response.text
    assert "IQ 116" not in response.text
    assert "/models/moonshotai/kimi-k2.6/pricing" in response.text
    assert "/models/z-ai/glm-5.1/providers" in response.text
    assert "openrouter.ai" not in response.text.lower()
    assert "Which should I use, MoonshotAI Kimi K2.6 or Z.AI GLM 5.1?" in response.text
    assert "Can I test MoonshotAI Kimi K2.6 and Z.AI GLM 5.1 with the same API?" in response.text
    comparison_schema = _json_ld(response.text)
    assert "FAQPage" in json.dumps(comparison_schema)


def test_model_comparison_search_titles_surface_buyer_decision_factors() -> None:
    gemma = Model(
        id="google/gemma-4-31b-it",
        name="Google: Gemma 4 31B",
        provider="google",
        context_length=128_000,
    )
    gpt_oss = Model(
        id="openai/gpt-oss-120b",
        name="OpenAI: gpt-oss-120b",
        provider="openai",
        context_length=128_000,
    )
    deepseek = Model(
        id="deepseek/deepseek-v4-flash",
        name="DeepSeek: DeepSeek V4 Flash 0423",
        provider="deepseek",
        context_length=128_000,
    )
    nemotron = Model(
        id="nvidia/nemotron-3-ultra-550b-a55b",
        name="NVIDIA: Nemotron 3 Ultra",
        provider="nvidia",
        context_length=128_000,
    )

    untimed: dict[str, object] = {"both_timed": False}
    timed: dict[str, object] = {"both_timed": True}
    assert _seo_comparison_title(gemma, gpt_oss, untimed) == (
        "Google Gemma 4 31B vs OpenAI gpt-oss-120b: Price & Context"
    )
    assert _seo_comparison_title(gemma, gpt_oss, timed) == (
        "Google Gemma 4 31B vs OpenAI gpt-oss-120b: Price & Speed"
    )
    assert _seo_comparison_title(deepseek, nemotron, untimed) == (
        "DeepSeek V4 Flash 0423 vs NVIDIA Nemotron 3 Ultra Pricing"
    )

    # Context-title pairs name both windows in the shorter form that fits, and
    # drop the suffix rather than the model names when neither fits.
    qwen = Model(id="qwen/qwen3.8-27b", name="Qwen: Qwen3.8 27B", provider="qwen", context_length=65_536)
    inkling = Model(
        id="thinkingmachines/inkling", name="Thinking Machines: Inkling", provider="thinkingmachines",
        context_length=131_072,
    )
    assert _seo_comparison_title(qwen, inkling, untimed) == (
        "Qwen3.8 27B vs Thinking Machines Inkling: 66K/131K context"
    )
    long_qwen = replace(qwen, name="Qwen: Qwen3.8 27B Instruct Long Context Preview")
    assert _seo_comparison_title(long_qwen, inkling, untimed) == (
        "Qwen3.8 27B Instruct Long Context Preview vs Thinking Machines Inkling"
    )


def test_long_comparison_titles_preserve_model_identity_in_all_metadata(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from trusted_router.routes import public

    _serve_glm_51(monkeypatch)
    names = {
        "moonshotai/kimi-k2.6": "MoonshotAI: Kimi K2.6  Long Context Preview 2026 ",
        "z-ai/glm-5.1": "Z.ai: GLM 5.1 Reasoning Extended Context 2026",
    }
    for model_id, name in names.items():
        monkeypatch.setitem(public.MODELS, model_id, replace(public.MODELS[model_id], name=name))
    expected = (
        "Kimi K2.6 Long Context Preview 2026 vs GLM 5.1 Reasoning Extended Context 2026"
    )
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")
    assert response.status_code == 200
    assert f"<title>{expected}</title>" in response.text
    assert f'property="og:title" content="{expected}"' in response.text
    assert f'name="twitter:title" content="{expected}"' in response.text


def test_model_comparison_meta_description_leads_with_generated_verdict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep the cheaper model stable across hourly price and availability changes.
    drop_routes(monkeypatch, "moonshotai/kimi-k2.6")
    drop_routes(monkeypatch, "z-ai/glm-5.1")
    serve_on_fixture_route(
        monkeypatch, "moonshotai/kimi-k2.6", "together", author="moonshotai",
        prompt_price_microdollars_per_million_tokens=500_000,
        completion_price_microdollars_per_million_tokens=2_000_000,
    )
    _serve_glm_51(monkeypatch)
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")

    assert response.status_code == 200
    match = re.search(r'<meta name="description" content="([^"]+)">', response.text)
    assert match is not None
    description = html_lib.unescape(match.group(1))
    assert "Kimi K2.6" in description
    assert "lower price per 1M input + 1M output tokens" in description
    assert "speed" not in description
    assert "compare current API pricing" not in description
    assert len(description) <= 160


def test_model_comparison_surfaces_distinct_measured_route_metrics(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import dashboard

    def measured(model_id: str, **_kwargs: object) -> list[dict[str, object]]:
        if model_id == "moonshotai/kimi-k2.6":
            return [
                {
                    "provider": "together",
                    "sample_count": 9,
                    "p50_ttft_ms": 180,
                    "p50_tokens_per_second": 75.0,
                    "throughput_sample_count": 6,
                    "uptime": 0.995,
                }
            ]
        return [
            {
                "provider": "zai",
                "sample_count": 11,
                "p50_ttft_ms": 120,
                "p50_tokens_per_second": 48.0,
                "throughput_sample_count": 7,
                "uptime": 1.0,
            }
        ]

    monkeypatch.setattr(dashboard, "measured_for_model", measured)
    _serve_glm_51(monkeypatch)
    # The comparison directory holds this pair and one neighbour, whichever
    # pairs the catalog's route counts rank into it today.
    kimi, glm_51, glm_53 = (
        dashboard.MODELS[model_id]
        for model_id in ("moonshotai/kimi-k2.6", "z-ai/glm-5.1", "z-ai/glm-5.3")
    )
    monkeypatch.setattr(
        dashboard, "_model_comparison_pairs", lambda: ((kimi, glm_51), (kimi, glm_53)),
    )
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")

    assert response.status_code == 200
    assert "Throughput" in response.text
    assert "75 tok/s" in response.text
    assert "48 tok/s" in response.text
    assert "Recent route uptime range" in response.text
    assert "99.50%" in response.text
    assert "100.00%" in response.text
    assert "More comparisons" in response.text
    assert 'href="/compare/models">All comparisons' in response.text
    # Both directory neighbours are linked, so every pair stays reachable.
    assert 'href="/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.3"' in response.text


def test_comparison_verdict_wording_matches_the_numbers() -> None:
    from trusted_router.dashboard import (
        _compare_dollars,
        _compare_tokens,
        _price_phrase,
        _short_price_phrase,
    )

    assert _price_phrase(1.1) is None  # under 25% stays out of the verdict
    assert _price_phrase(1.5) == "costs less"  # not "about half as much"
    assert _price_phrase(2.0) == "costs about half as much"
    assert _price_phrase(3.13) == "costs about a third as much"
    assert _price_phrase(12.0) == "costs under a tenth as much"
    # The phone verdict keeps the same cut-offs with shorter words.
    assert _short_price_phrase(1.1) is None
    assert _short_price_phrase(1.5) == "is cheaper"
    assert _short_price_phrase(2.0) == "is 2× cheaper"
    assert _short_price_phrase(3.13) == "is 3× cheaper"
    assert _short_price_phrase(9.6) == "is 10× cheaper"
    assert _short_price_phrase(12.0) == "is over 10× cheaper"
    assert _compare_tokens(163_840) == "164K"
    assert _compare_tokens(999_600) == "1M"
    assert _compare_tokens(1_048_576) == "1.05M"
    assert _compare_dollars(675_200) == "$0.68"
    assert _compare_dollars(10) == "$0.00001"


@pytest.mark.parametrize("kimi_sooner", [True, False])
def test_comparison_hero_short_verdict_flips_with_the_full_one(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    kimi_sooner: bool,
) -> None:
    from bs4 import BeautifulSoup

    from trusted_router import dashboard

    fast, slow = 120, 480

    def measured(model_id: str, **_kwargs: object) -> list[dict[str, object]]:
        kimi = model_id == "moonshotai/kimi-k2.6"
        return [{
            "provider": "together" if kimi else "zai",
            "sample_count": 9,
            "p50_ttft_ms": fast if kimi == kimi_sooner else slow,
            "uptime": 1.0,
        }]

    monkeypatch.setattr(dashboard, "measured_for_model", measured)
    _serve_glm_51(monkeypatch)
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")
    assert response.status_code == 200
    hero = BeautifulSoup(response.text, "html.parser").select_one(".compare-hero")
    assert hero is not None
    full = hero.select_one(".compare-verdict-full").get_text()
    short = hero.select_one(".compare-verdict-short").get_text()

    def sentence_with(text: str, phrase: str) -> str:
        return next(part for part in text.split(". ") if phrase in part)

    winner = "Kimi K2.6" if kimi_sooner else "GLM 5.1"
    assert sentence_with(full, "starts answering sooner").startswith(winner)
    assert sentence_with(short, "answers sooner").startswith(winner)
    assert "starts answering" not in short
    assert full.endswith("One API key runs both.")
    assert "One API key" not in short


def test_comparison_hero_has_no_button_and_header_says_sign_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bs4 import BeautifulSoup

    _serve_glm_51(monkeypatch)
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    hero = page.select_one(".compare-hero")
    assert hero is not None
    assert hero.select("button, .compare-cta-note") == []
    # The header keeps the site-wide Sign up, which opens sign-up mode.
    header_button = page.select_one(".trnav .signin")
    assert header_button is not None
    assert header_button.get_text(strip=True) == "Sign up"
    assert header_button.get("data-signin-mode") == "signup"


def test_comparison_table_tints_each_rows_better_value(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bs4 import BeautifulSoup

    from trusted_router import dashboard

    def measured(model_id: str, **_kwargs: object) -> list[dict[str, object]]:
        # Kimi has the higher throughput, GLM 5.1 the faster first token.
        fastest = model_id == "moonshotai/kimi-k2.6"
        return [
            {
                "provider": "together" if fastest else "zai",
                "sample_count": 9,
                "p50_ttft_ms": 180 if fastest else 120,
                "p50_tokens_per_second": 75.0 if fastest else 48.0,
                "throughput_sample_count": 6,
                "uptime": 1.0,
            }
        ]

    monkeypatch.setattr(dashboard, "measured_for_model", measured)
    _serve_glm_51(monkeypatch)
    response = client.get("/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")

    def winners(key: str) -> list[bool]:
        row = soup.select_one(f".compare-table tr.compare-row-{key}")
        assert row is not None, key
        return ["is-win" in (cell.get("class") or []) for cell in row.find_all("td")]

    assert winners("ttft") == [False, True]  # lower first-token time wins
    assert winners("throughput") == [True, False]  # higher throughput wins
    lead = soup.select_one(".compare-lead").get_text(" ", strip=True)
    assert re.search(r"Kimi K2\.6 [^.]*generates faster\.", lead), lead
    assert re.search(r"GLM 5\.1 [^.]*starts answering sooner\.", lead), lead
    # Each wins one speed row, so neither is "Best for speed".
    best = soup.select_one(".compare-table tr.compare-row-best")
    assert best is None or "Speed" not in best.get_text()


def test_reversed_model_comparison_redirects_to_stable_canonical(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_glm_51(monkeypatch)
    canonical_path = "/compare/models/moonshotai/kimi-k2.6/vs/z-ai/glm-5.1"
    canonical = client.get(canonical_path, follow_redirects=False)
    assert canonical.status_code == 200
    assert (
        f'<link rel="canonical" href="https://trustedrouter.com{canonical_path}">' in canonical.text
    )

    reversed_page = client.get(
        "/compare/models/z-ai/glm-5.1/vs/moonshotai/kimi-k2.6",
        follow_redirects=False,
    )
    assert reversed_page.status_code == 301
    assert reversed_page.headers["location"] == canonical_path


def test_model_comparison_directory_links_every_sitemap_pair(client: TestClient) -> None:
    sitemap = client.get("/sitemap-comparisons.xml")
    sitemap_pairs = set(
        re.findall(
            r"<loc>https://trustedrouter\.com(/compare/models/[^<]+/vs/[^<]+)</loc>",
            sitemap.text,
        )
    )
    expected_page_count = (
        len(sitemap_pairs) + MODEL_COMPARE_PAGE_SIZE - 1
    ) // MODEL_COMPARE_PAGE_SIZE

    first = client.get("/compare/models")
    assert first.status_code == 200
    assert "Compare AI models" in first.text
    assert f'href="/compare/models/page/{expected_page_count}"' in first.text

    linked_paths: set[str] = set()
    for page in range(1, expected_page_count + 1):
        path = "/compare/models" if page == 1 else f"/compare/models/page/{page}"
        response = client.get(path)
        assert response.status_code == 200, path
        linked_paths.update(
            re.findall(
                r'href="(/compare/models/[^\"]+/vs/[^\"]+)"',
                response.text,
            )
        )

    from trusted_router.public_model_history import visible_history_pairs

    history_paths = {f"/compare/models/{a}/vs/{b}" for a, b in visible_history_pairs()}
    assert history_paths <= sitemap_pairs
    assert len(sitemap_pairs - history_paths) == 2_600
    assert linked_paths == sitemap_pairs
    assert all(
        left.casefold() < right.casefold()
        for pair in sitemap_pairs
        for left, right in [pair.removeprefix("/compare/models/").split("/vs/", 1)]
    )


def test_model_comparison_graph_covers_every_public_model() -> None:
    from trusted_router.dashboard import _model_comparison_pairs, _public_models_for_seo

    represented = {
        model.id.casefold() for left, right in _model_comparison_pairs() for model in (left, right)
    }
    assert {model.id.casefold() for model in _public_models_for_seo()} <= represented


def test_model_comparison_graph_gives_every_page_two_inbound_neighbors() -> None:
    from trusted_router.dashboard import (
        _model_comparison_neighbor_index,
        _model_comparison_pairs,
    )

    neighbor_index = _model_comparison_neighbor_index()
    expected_paths = {
        f"/compare/models/{left.id}/vs/{right.id}"
        for left, right in _model_comparison_pairs()
    }
    inbound_counts = {path: 0 for path in expected_paths}

    assert set(neighbor_index) == expected_paths
    for source, neighbors in neighbor_index.items():
        assert len(neighbors) == 2
        assert {relation for _href, _label, _short, relation in neighbors} == {"Previous", "Next"}
        for href, _label, _short, _relation in neighbors:
            assert href != source
            assert href in inbound_counts
            inbound_counts[href] += 1

    assert set(inbound_counts.values()) == {2}


def test_resources_directory_links_previous_orphan_pages(client: TestClient) -> None:
    response = client.get("/resources")
    assert response.status_code == 200
    expected_paths = {
        "/apps",
        "/aws-bedrock-alternative",
        "/azure-openai-alternative",
        "/benchmarks",
        "/best-llm-router",
        "/claude-api-privacy",
        "/cline-api-provider",
        "/compare",
        "/compare/litellm",
        "/compare/vercel-ai-gateway",
        "/confidential-computing-llm",
        "/badge",
        "/customers/robot-robot-human",
        "/deepseek-api-privacy",
        "/eu-ai-act-llm-compliance",
        "/gdpr-compliant-llm-api",
        "/gemini-flash-alternative",
        "/glm-5-api",
        "/gpt-oss-120b-api",
        "/groq-alternative",
        "/litellm-alternative",
        "/llm-api-for-financial-services",
        "/llm-api-for-law-firms",
        "/llm-data-residency",
        "/llm-document-processing",
        "/llm-failover",
        "/latest-model-apis",
        "/minimax-m3-api",
        "/new-york-token-exchange",
        "/portkey-alternative",
        "/private-llm-api",
        "/rankings",
        "/sillytavern-api",
        "/tinfoil-alternative",
        "/trustedos",
        "/vertex-ai-alternative",
    }
    for path in expected_paths:
        assert f'href="{path}"' in response.text, path

    footer = client.get("/")
    assert 'href="/about"' in footer.text
    assert 'href="/contact"' in footer.text
    assert 'href="/customers/robot-robot-human"' in footer.text
    assert 'href="/careers"' in footer.text
    assert 'href="https://discord.gg/FREVts9KAG"' in footer.text
    footer_markup = footer.text.split('<footer class="site-footer"', maxsplit=1)[1]
    assert 'href="/china-ai-models"' not in footer_markup


def test_new_york_token_exchange_page_and_discovery_links(client: TestClient) -> None:
    landing = client.get("/new-york-token-exchange")
    homepage = client.get("/")
    resources = client.get("/resources")

    assert landing.status_code == homepage.status_code == resources.status_code == 200
    assert (
        '<link rel="canonical" href="https://trustedrouter.com/new-york-token-exchange">'
        in landing.text
    )
    title = "NY Token Exchange (NYTE) for Enterprise AI | TrustedRouter"
    assert f"<title>{title}</title>" in landing.text
    assert f'<meta property="og:title" content="{title}">' in landing.text
    assert f'<meta name="twitter:title" content="{title}">' in landing.text
    assert "New York Token Exchange, or NYTE" in landing.text
    assert "not a cryptocurrency, securities, or financial exchange" in landing.text
    assert landing.text.count('href="https://nytokenexchange.com/"') >= 2
    assert 'href="https://nytokenexchange.com/">New York Token Exchange</a>' in resources.text


def test_homepage_consolidates_ai_router_intent(client: TestClient) -> None:
    homepage = client.get("/")
    router = client.get("/best-llm-router")

    assert homepage.status_code == router.status_code == 200
    assert '<a href="/best-llm-router">AI router comparison</a>' in homepage.text
    assert "<title>Best AI Router &amp; LLM Gateway 2026: Providers Compared</title>" in router.text
    assert "Every AI router in this comparison" in router.text


def test_high_authority_pages_link_the_primary_intent_hubs(client: TestClient) -> None:
    primary_hubs = {
        "/compare",
        "/compare/models",
        "/private-llm-api",
        "/eu",
        "/openrouter-alternative",
        "/docs/agent-setup",
    }
    homepage = client.get("/")
    resources = client.get("/resources")
    assert homepage.status_code == resources.status_code == 200
    for path in primary_hubs:
        assert f'href="{path}"' in homepage.text, path
        assert f'href="{path}"' in resources.text, path

    for heading in [
        "AI gateways",
        "Private and ZDR APIs",
        "EU AI infrastructure",
        "OpenRouter alternatives",
        "Agents and coding tools",
        "Production use cases",
    ]:
        assert heading in resources.text

    eu = client.get("/eu")
    private = client.get("/private-llm-api")
    migration = client.get("/openrouter-alternative")
    agents = client.get("/docs/agent-setup")
    comparisons = client.get("/compare/models")
    assert 'href="/llm-data-residency"' in eu.text
    assert 'href="/providers"' in private.text
    assert 'href="/docs/migrate-from-openrouter"' in migration.text
    assert 'href="/compare/models"' in agents.text
    assert 'href="/leaderboard"' in comparisons.text


def test_openrouter_alternatives_page_matches_comparison_intent(
    client: TestClient,
) -> None:
    response = client.get("/openrouter-alternative")

    assert response.status_code == 200
    assert (
        "<title>OpenRouter Alternatives: OpenAI-Compatible Hosted APIs</title>"
        in response.text
    )
    assert "TrustedRouter | TrustedRouter" not in response.text
    assert (
        '<link rel="canonical" href="https://trustedrouter.com/openrouter-alternative">'
        in response.text
    )
    assert "<h1>OpenRouter alternatives for the OpenAI SDK</h1>" in response.text
    assert 'class="v2-dates"' not in response.text
    assert 'class="v2-section-date"' not in response.text
    assert "TrustedRouter is a hosted, OpenAI-compatible AI gateway" in response.text
    assert "TrustedRouter vs 9 OpenRouter alternatives" in response.text
    assert "OpenAI-compatible hosted API" in response.text
    assert "SiliconFlow vs OpenRouter" in response.text
    assert "Eden AI vs OpenRouter" in response.text
    for path in [
        "/compare/openrouter",
        "/compare/litellm",
        "/compare/portkey",
        "/compare/vercel-ai-gateway",
        "/compare/cloudflare-ai-gateway",
        "/compare/helicone",
        "/compare/requesty",
        "/compare/aws-bedrock",
        "/compare/google-vertex-ai",
        "/providers",
    ]:
        assert f'href="{path}"' in response.text
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(response.text, "html.parser")
    main = soup.select_one("main")
    assert main is not None
    assert len(main.select("h1")) == 1
    assert main.select_one('a[href="#openai-sdk"]')
    assert "client.chat.completions.create" in main.select_one("#openai-sdk").get_text()
    assert main.select_one('a[href="/leaderboard/ultrafast"]')
    assert main.select_one("#quick-answer-heading").get_text() == (
        "What is the best OpenRouter alternative in 2026?"
    )
    assert "What the Stripe deal means for OpenRouter users" in main.get_text()
    assert "$6.75" in main.get_text()
    assert len(main.select("table.v2-stack")) == 4
    forbidden_domains = (
        "openrouter.ai", "requesty.ai", "portkey.ai", "litellm.ai", "vercel.com",
        "cloudflare.com", "helicone.ai", "amazon.com", "google.com",
        "mintlify.com", "paloaltonetworks.com",
    )
    for link in main.select("a[href]"):
        hostname = urlsplit(link["href"]).hostname or ""
        assert not any(
            hostname == domain or hostname.endswith("." + domain)
            for domain in forbidden_domains
        ), link["href"]
    for link in main.select('[aria-labelledby="sources-heading"] a[rel]'):
        assert {"nofollow", "noopener"}.issubset(link["rel"])
    assert main.select_one(".seo-evidence") is not None
    assert main.select_one(".seo-evidence").find_next_sibling("section").get(
        "aria-label"
    ) == "Frequently asked questions"
    assert '/static/openrouter-alternative.css?v=' in response.text
    assert '/static/openrouter-alternative.css?v=' not in client.get("/eu").text

    payload = _json_ld(response.text)
    graph = payload["@graph"]
    graph_types = {item["@type"] for item in graph}
    assert {"BreadcrumbList", "WebPage", "ItemList", "FAQPage"}.issubset(graph_types)
    alternatives = next(
        item
        for item in graph
        if item["@type"] == "ItemList"
        and item["name"] == "OpenRouter alternatives compared by TrustedRouter"
    )
    faq = next(item for item in graph if item["@type"] == "FAQPage")
    visible_faq = main.select(".faq-panel details")
    assert len(faq["mainEntity"]) == len(visible_faq) == 11
    for entry, visible in zip(faq["mainEntity"], visible_faq, strict=True):
        assert entry["name"] == visible.summary.get_text()
        assert entry["acceptedAnswer"]["text"] == visible.p.get_text()
    page = next(item for item in graph if item["@type"] == "WebPage")
    assert page["dateModified"] == "2026-12-27"
    assert alternatives["itemListElement"][1]["name"] == "Requesty"
    assert alternatives["numberOfItems"] == 10
    assert "Which OpenRouter alternative can I self-host?" in response.text
    assert response.text.count("Start building") == 4


def test_exact_intent_search_landings_are_message_matched(client: TestClient) -> None:
    cases = {
        "/openrouter-alternative": (
            "Switch from OpenRouter in one base URL.",
            "Start building",
        ),
        "/private-llm-api": (
            "Make your first confidential API request",
            "Create key and test privately",
        ),
        "/llm-failover": (
            "Your uptime should not depend on one provider's status page.",
            "Create key and test failover",
        ),
        "/latest-model-apis": (
            "Try the models developers are evaluating now.",
            "Create key and run a model",
        ),
    }

    for path, expected in cases.items():
        response = client.get(
            f"{path}?utm_source=google&utm_medium=paid_search"
            "&utm_campaign=exact_intent_test&utm_content=rsa1"
        )
        assert response.status_code == 200, path
        for text in expected:
            assert text in response.text, (path, text)
        assert 'data-action="open-signin"' in response.text
        assert f'<link rel="canonical" href="https://trustedrouter.com{path}">' in response.text
        assert "utm_campaign" not in response.text


def test_latest_model_api_landing_links_current_catalog_routes(client: TestClient) -> None:
    response = client.get("/latest-model-apis")

    assert response.status_code == 200
    assert 'href="/models/moonshotai/kimi-k3"' in response.text
    assert 'href="/models/z-ai/glm-5.2"' in response.text
    assert 'href="/models/deepseek/deepseek-v4-pro"' in response.text
    assert 'href="/models/google/gemini-3.6-flash"' in response.text
    assert "No card required." in response.text
    assert "Upstream guarantees differ" in response.text

    sitemap = client.get("/sitemap-core.xml")
    assert sitemap.status_code == 200
    assert "https://trustedrouter.com/latest-model-apis" in sitemap.text


def test_retired_model_pages_redirect_to_current_catalog_entries(client: TestClient) -> None:
    redirects = {
        "/models/deepseek/deepseek-chat-v3.1/performance": ("/models/deepseek/deepseek-v3.1"),
    }
    for path, target in redirects.items():
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 301, path
        assert response.headers["location"] == target


def test_gemini_pro_image_has_its_own_page(client: TestClient) -> None:
    path = "/models/google/gemini-3-pro-image"
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 200
    assert f'https://trustedrouter.com{path}"' in response.text


@pytest.mark.usefixtures("isolated_comparison_catalog")
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(
    ("requested", "canonical"),
    [
        ("meta-llama/llama-4-scout", "meta-llama/llama-4-scout-17b-16e-instruct"),
        ("meta-llama/llama-4-scout/providers", "meta-llama/llama-4-scout-17b-16e-instruct/providers"),
        ("mistralai/mistral-small-3.2-24b-instruct", "mistralai/mistral-small-3.2-24b-instruct-2506"),
        ("MistralAI/Mistral-Small-3.2-24B-Instruct/performance", "mistralai/mistral-small-3.2-24b-instruct-2506/performance"),
        ("nvidia/Nemotron-3-Ultra-550b-a55b", "nvidia/nemotron-3-ultra-550b-a55b"),
        ("xiaomi/mimo-v2-flash", "xiaomimimo/mimo-v2-flash"),
        ("xiaomi/mimo-v2-flash/pricing", "xiaomimimo/mimo-v2-flash/pricing"),
        ("Xiaomi/MiMo-V2-Flash", "xiaomimimo/mimo-v2-flash"),
        ("Xiaomi/MiMo-V2-Flash/pricing", "xiaomimimo/mimo-v2-flash/pricing"),
        ("nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B", "nvidia/nemotron-3-ultra-550b-a55b"),
        ("nvidia/nvidia-nemotron-3-ultra-550b-a55b/providers", "nvidia/nemotron-3-ultra-550b-a55b/providers"),
        ("zai-org/glm-4.5", "z-ai/glm-4.5"),
        ("nvidia/nemotron-120b-a12b", "nvidia/nemotron-3-120b-a12b"),
        ("lightning-ai/nemotron-3-nano-omni-30b-a3b-reasoning", "nvidia/nemotron-3-nano-omni-reasoning-30b-a3b"),
        ("MiniMaxAI/MiniMax-M2.5/providers", "minimax/minimax-m2.5/providers"),
        ("anthropic/claude-haiku-4-5-20251001", "anthropic/claude-haiku-4.5"),
        ("anthropic/claude-opus-4-5-20251101", "anthropic/claude-opus-4.5"),
        ("anthropic/claude-opus-4-6", "anthropic/claude-opus-4.6"),
        ("cerebras/gemma-4-31b", "google/gemma-4-31b-it"),
        ("cerebras/zai-glm-4.7", "z-ai/glm-4.7"),
        ("moonshotai/kimi-k2-7-code", "moonshotai/kimi-k2.7-code"),
        ("nvidia/nemotron-3-super", "nvidia/nemotron-3-super-120b-a12b"),
        ("thinkingmachines/inkling-1m", "thinkingmachines/inkling"),
        ("xiaomimimo/mimo-v2.5", "xiaomi/mimo-v2.5"),
        ("xiaomimimo/mimo-v2.5-pro", "xiaomi/mimo-v2.5-pro"),
        ("moonshotai/kimi-k2-5", "moonshotai/kimi-k2.5"),
    ],
)
def test_model_aliases_redirect_once_to_existing_pages(
    client: TestClient, method: str, requested: str, canonical: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.routes import public

    # Alias behavior must not depend on whether an upstream retired the
    # target today. Keep an explicitly existing target for this route test.
    model_id = "/".join(canonical.split("/")[:2])
    monkeypatch.setitem(
        public.MODELS, model_id, replace(public.MODELS["z-ai/glm-5.3"], id=model_id),
    )
    response = client.request(method, f"/models/{requested}", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == f"/models/{canonical}"
    target = client.request(method, response.headers["location"], follow_redirects=False)
    assert target.status_code == 200


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_consolidated_qwen_pricing_redirects_to_canonical_page(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    # The model on its one route, Venice's, a fixture route: the catalog
    # carries it even if Venice has delisted it.
    serve_on_fixture_route(
        monkeypatch, "qwen/qwen-3-8-27b", "venice", author="venice", upstream_id="qwen-3-8-27b"
    )
    response = client.request(
        method,
        "/models/qwen/qwen-3-8-27b/pricing",
        follow_redirects=False,
    )
    assert response.status_code == 301
    assert response.headers["location"] == "/models/qwen/qwen3.8-27b/pricing"
    assert client.request(method, response.headers["location"]).status_code == 200


def test_one_route_qwen_pricing_redirect_requires_live_overview(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.routes import public

    # Absent from the catalog, whether it lists the model today or not.
    monkeypatch.delitem(public.MODELS, "qwen/qwen-3-8-27b", raising=False)
    monkeypatch.delitem(public.MODELS, "qwen/qwen3.8-27b", raising=False)
    response = client.get(
        "/models/qwen/qwen-3-8-27b/pricing",
        follow_redirects=False,
    )
    assert response.status_code == 404
    assert "location" not in response.headers


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("suffix", ["", "/pricing"])
@pytest.mark.parametrize(
    ("requested", "canonical"),
    [
        ("xiaomi/mimo-v2-flash", "xiaomimimo/mimo-v2-flash"),
        ("MiniMaxAI/MiniMax-M2.5", "minimax/minimax-m2.5"),
    ],
)
@pytest.mark.usefixtures("isolated_comparison_catalog")
def test_model_alias_does_not_redirect_to_a_missing_target(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str, suffix: str,
    requested: str, canonical: str,
) -> None:
    from trusted_router.routes import public

    monkeypatch.delitem(public.MODELS, canonical, raising=False)
    response = client.request(
        method, f"/models/{requested}{suffix}", follow_redirects=False,
    )
    assert response.status_code == 404
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "path",
    [
        "/models/nvidia/unknown-model",
        "/models/xiaomi/mimo-v2-flash/unknown-section",
        "/compare/models/xiaomi/mimo-v2-flash/vs/unknown/model",
        "/compare/models/xiaomi/mimo-v2-flash/vs/xiaomimimo/mimo-v2-flash",
    ],
)
def test_model_normalization_preserves_unknown_and_invalid_pair_404s(
    client: TestClient, path: str,
) -> None:
    assert client.get(path, follow_redirects=False).status_code == 404


def test_model_comparison_normalizes_alias_case_and_order_in_one_redirect(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both models are carried here on fixture routes, whoever lists them today.
    serve_on_fixture_route(monkeypatch, "z-ai/glm-4.5", "zai", author="zai")
    serve_on_fixture_route(
        monkeypatch, "nvidia/nemotron-3-ultra-550b-a55b", "fireworks", author="nvidia"
    )
    response = client.get(
        "/compare/models/Zai-Org/GLM-4.5/vs/nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B",
        follow_redirects=False,
    )
    assert response.status_code == 301
    assert response.headers["location"] == (
        "/compare/models/nvidia/nemotron-3-ultra-550b-a55b/vs/z-ai/glm-4.5"
    )
    assert client.get(response.headers["location"], follow_redirects=False).status_code == 200


def test_model_normalization_requires_live_unambiguous_targets(monkeypatch) -> None:
    from trusted_router.routes import public

    monkeypatch.setattr(public, "MODELS", {"native/MixedCase": object()})
    assert public._canonical_public_model_id("native/MixedCase") == "native/MixedCase"
    assert public._canonical_public_model_id("NATIVE/mixedcase") == "native/MixedCase"
    assert public._canonical_public_model_id("xiaomi/mimo-v2-flash") == "xiaomi/mimo-v2-flash"
    monkeypatch.setattr(public, "MODELS", {"native/Case": object(), "native/case": object()})
    assert public._canonical_public_model_id("native/Case") == "native/Case"
    assert public._canonical_public_model_id("native/CASE") == "native/CASE"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("suffix", ["", "/performance"])
def test_gemini_provider_alias_preserves_section(
    client: TestClient, method: str, suffix: str,
) -> None:
    target = f"/providers/google-ai-studio{suffix}"
    response = client.request(method, f"/providers/gemini{suffix}", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == target
    assert client.request(method, target, follow_redirects=False).status_code == 200


def test_provider_alias_requires_live_target_and_preserves_native_id(monkeypatch) -> None:
    from trusted_router.routes import public

    monkeypatch.setattr(public, "PROVIDERS", {})
    assert public._canonical_public_provider_slug("gemini") == "gemini"
    monkeypatch.setattr(public, "PROVIDERS", {"google-ai-studio": object()})
    assert public._canonical_public_provider_slug("gemini") == "google-ai-studio"
    assert public._canonical_public_provider_slug("unknown") == "unknown"
    monkeypatch.setitem(public.PROVIDERS, "gemini", object())
    assert public._canonical_public_provider_slug("gemini") == "gemini"


@pytest.mark.usefixtures("isolated_comparison_catalog")
def test_mistral_alias_comparison_redirects_directly_to_canonical_order(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.routes import public

    canonical_id = "mistralai/mistral-small-3.2-24b-instruct-2506"
    monkeypatch.delitem(public.MODELS, "mistralai/mistral-small-3.2-24b-instruct", raising=False)
    monkeypatch.setitem(public.MODELS, canonical_id, replace(public.MODELS["z-ai/glm-5.3"], id=canonical_id))
    response = client.get(
        "/compare/models/z-ai/glm-5.3/vs/mistralai/mistral-small-3.2-24b-instruct",
        follow_redirects=False,
    )
    target = f"/compare/models/{canonical_id}/vs/z-ai/glm-5.3"
    assert response.status_code == 301
    assert response.headers["location"] == target
    assert client.get(target, follow_redirects=False).status_code == 200


def test_native_mixed_case_model_page_remains_canonical(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A provider's native mixed-case id, carried on a fixture route.
    serve_on_fixture_route(monkeypatch, "Sao10K/L3-8B-Stheno-v3.2", "novita", author="novita")
    path = "/models/Sao10K/L3-8B-Stheno-v3.2"
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 200
    assert f'<link rel="canonical" href="https://trustedrouter.com{path}">' in response.text


def test_benchmarks_and_rankings_pages_link_model_clusters(client: TestClient) -> None:
    for path in ["/benchmarks", "/rankings"]:
        response = client.get(path)
        assert response.status_code == 200
        assert "/models/minimax/minimax-m3/benchmarks" in response.text
        assert "/models/minimax/minimax-m3/api" not in response.text
        assert "/models/minimax/minimax-m3/uptime" not in response.text
        assert "/providers/minimax" in response.text
        assert "aiiq.org" not in response.text
        assert "openrouter.ai" not in response.text.lower()


def test_first_body_image_picks_first_in_document_order() -> None:
    from trusted_router.dashboard import _first_body_image

    assert _first_body_image("<p>no imagery</p>") is None
    assert _first_body_image('<p>x</p><img src="/a.png" alt="a"><svg></svg>') == ("img", "/a.png")
    assert _first_body_image('<figure><svg viewBox="0 0 1 1"></svg></figure>') == ("svg", "")
    # whichever appears first wins
    assert _first_body_image('<svg></svg><img src="/b.png">')[0] == "svg"


def test_blog_post_og_image_uses_first_image_else_default(client: TestClient) -> None:
    training = client.get("/blog/they-are-still-training-on-your-data")
    training_card = (
        "https://trustedrouter.com/static/og/blog/they-are-still-training-on-your-data.png"
    )
    assert f'property="og:image" content="{training_card}"' in training.text
    assert f'name="twitter:image" content="{training_card}"' in training.text
    assert client.get("/static/og/blog/they-are-still-training-on-your-data.png").status_code == 200

    privacy = client.get("/blog/no-log-is-a-promise-attestation-is-proof")
    privacy_card = (
        "https://trustedrouter.com/static/og/blog/no-log-is-a-promise-attestation-is-proof.png"
    )
    assert f'property="og:image" content="{privacy_card}"' in privacy.text
    assert f'name="twitter:image" content="{privacy_card}"' in privacy.text
    assert (
        client.get("/static/og/blog/no-log-is-a-promise-attestation-is-proof.png").status_code
        == 200
    )

    sign_in = client.get("/blog/sign-in-with-trustedrouter")
    sign_in_card = "https://trustedrouter.com/static/og/sign-in-with-trustedrouter.png"
    assert f'property="og:image" content="{sign_in_card}"' in sign_in.text
    assert f'name="twitter:image" content="{sign_in_card}"' in sign_in.text

    socrates = client.get("/blog/socrates-1.1-terminal-bench-hard-72")
    socrates_card = (
        "https://trustedrouter.com/static/og/blog/socrates-1.1-terminal-bench-hard-72.png"
    )
    assert f'property="og:image" content="{socrates_card}"' in socrates.text
    assert f'name="twitter:image" content="{socrates_card}"' in socrates.text
    assert client.get("/static/og/blog/socrates-1.1-terminal-bench-hard-72.png").status_code == 200
    assert client.get("/static/og/blog/socrates-1.1-terminal-bench-hard-72.svg").status_code == 200
    assert client.get("/static/blog/terminal-bench-hard-subset.jpg").status_code == 200

    # post that opens with an inline <svg> -> its rasterized card
    sota = client.get("/blog/fusion-evals-open-source")
    card = "https://trustedrouter.com/static/og/blog/fusion-evals-open-source.png"
    assert f'property="og:image" content="{card}"' in sota.text
    assert f'name="twitter:image" content="{card}"' in sota.text
    assert "static/og/blog/fusion-evals-open-source.png" in json.dumps(_json_ld(sota.text))
    assert client.get("/static/og/blog/fusion-evals-open-source.png").status_code == 200
    # the card alt is the post title, not the generic brand alt
    assert (
        'property="og:image:alt" content="New SOTA: TrustedRouter Synth beats Fable and Frontier"'
        in sota.text
    )

    # The diagram sweep gave every post an OG diagram, so each post now uses its
    # OWN rasterized card (the imageless -> default brand-card path is covered by
    # the _first_body_image unit tests above).
    plain = client.get("/blog/the-models-that-say-no")
    plain_card = "https://trustedrouter.com/static/og/blog/the-models-that-say-no.png"
    assert f'property="og:image" content="{plain_card}"' in plain.text


@pytest.mark.parametrize(
    ("slug", "title"),
    (
        ("native-swift-harness-no-electron", "Open Source all native Swift harness (NO Electron!)"),
        (
            "an-agent-that-hides-the-bill",
            "Quill Cowork has confidential mode and trusts you with the bill",
        ),
        (
            "sre-agent-on-three-clouds",
            "An SRE Agent on 3 clouds that keeps your site reliably up",
        ),
    ),
)
def test_recent_blog_posts_use_real_product_images(
    client: TestClient,
    slug: str,
    title: str,
) -> None:
    image_path = f"/static/og/blog/{slug}.png"
    image_url = f"https://trustedrouter.com{image_path}"

    post = client.get(f"/blog/{slug}")

    assert post.status_code == 200
    assert f"<h1>{title}</h1>" in post.text
    assert f'property="og:image" content="{image_url}"' in post.text
    assert f'name="twitter:image" content="{image_url}"' in post.text
    assert f'<img src="{image_path}"' in post.text
    assert client.get(image_path).status_code == 200


def test_axios_blog_post_links_source_and_conversion_path(client: TestClient) -> None:
    slug = "axios-tried-trustedrouter"
    image_path = f"/static/og/blog/{slug}.png"
    response = client.get(f"/blog/{slug}")

    assert response.status_code == 200
    assert "Axios tried TrustedRouter in under 30 seconds" in response.text
    assert (
        "https://www.axios.com/2026/08/25/"
        "routing-is-coming-for-the-frontier-ai-labs"
    ) in response.text
    assert 'href="/?reason=signin"' in response.text
    assert f'property="og:image" content="https://trustedrouter.com{image_path}"' in response.text
    assert f'name="twitter:image" content="https://trustedrouter.com{image_path}"' in response.text
    assert 'data-video-id="vfOj_im2A1o"' in response.text
    assert 'data-video-title="Joseph Perla demonstrates TrustedRouter onboarding"' in response.text
    assert "youtube.com/embed/vfOj_im2A1o" not in response.text
    assert response.text.index('data-video-id="vfOj_im2A1o"') < response.text.index(
        f'<img src="/static/og/blog/{slug}.svg"'
    )
    assert f'<img src="/static/og/blog/{slug}.svg"' in response.text
    assert client.get(image_path).status_code == 200
    assert client.get(f"/static/og/blog/{slug}.svg").status_code == 200

    index = client.get("/blog")
    assert index.status_code == 200
    assert f'href="/blog/{slug}"' in index.text
    assert f'src="https://trustedrouter.com{image_path}"' in index.text


def test_blog_index_uses_recent_product_images(client: TestClient) -> None:
    response = client.get("/blog")

    assert response.status_code == 200
    for slug in (
        "native-swift-harness-no-electron",
        "an-agent-that-hides-the-bill",
        "sre-agent-on-three-clouds",
    ):
        assert f'src="https://trustedrouter.com/static/og/blog/{slug}.png"' in response.text
    assert "Quill Cowork has confidential mode and trusts you with the bill" in response.text


def test_organization_same_as_only_lists_profiles_we_own() -> None:
    """sameAs is an identity claim, so every entry has to be a profile we hold.

    A sameAs pointing at a page that does not exist is worse than publishing
    nothing: it asks a search engine or agent to resolve an identity that will
    404, which muddies disambiguation instead of sharpening it. There is no
    Wikipedia article and no Wikidata entity for TrustedRouter as of
    2026-08-24, so neither is listed; this test exists so adding one is a
    deliberate act taken after the entity actually exists.
    """
    from trusted_router.config import Settings
    from trusted_router.dashboard import _organization_node

    node = _organization_node(Settings(environment="test", trusted_domain="trustedrouter.com"))
    same_as = node["sameAs"]
    assert isinstance(same_as, list)
    assert "https://github.com/Lore-Hex" in same_as
    assert "https://x.com/trustedrouter" in same_as
    assert not any("wikipedia.org" in url for url in same_as)
    assert not any("wikidata.org" in url for url in same_as)


def test_openrouter_catalog_omits_measurement_columns_without_changing_other_pages(client: TestClient) -> None:
    response = client.get("/openrouter-alternative")
    assert response.status_code == 200
    assert "Measured route</th>" not in response.text
    assert "No measurements yet" not in response.text
    assert "Live catalog evidence</span>" not in response.text
    assert ">All resources</a>" not in response.text
    assert ">Read the migration guide" not in response.text
    assert 'href="/docs/migrate-from-openrouter">Migration guide</a>' in response.text
    other = client.get("/litellm-alternative")
    assert other.status_code == 200
    assert "Measured route</th>" in other.text


def test_legacy_routing_guide_preserves_search_query(client: TestClient) -> None:
    response = client.get("/docs/routing?ref=article", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/docs/provider-routing?ref=article"
    assert client.get(response.headers["location"]).status_code == 200


def test_free_llm_api_page_lists_live_cheapest_models(client: TestClient) -> None:
    from trusted_router.dashboard import free_llm_api_models

    response = client.get("/free-llm-api")
    assert response.status_code == 200
    body = response.text
    models = free_llm_api_models()
    assert models
    for model in models:
        assert f'href="/models/{model["id"]}"' in body
    assert '"trustedrouter/cheap"' in body
    assert "<loc>https://trustedrouter.com/free-llm-api</loc>" in client.get("/sitemap-core.xml").text
    assert "/free-llm-api" in client.get("/llms.txt").text


def test_free_llm_api_offer_tag_ends_with_the_launch_offer(client: TestClient, monkeypatch) -> None:
    from trusted_router import dashboard

    # The offer's own date and route gate is covered in test_fortanix_launch.py;
    # here only the page's reaction to it matters, on any test clock.
    if not any(model["id"] == dashboard.LAUNCH_OFFER_MODEL_ID for model in dashboard.free_llm_api_models()):
        pytest.skip("the launch-offer model is not among the cheapest models on this clock")
    monkeypatch.setattr(dashboard, "fortanix_launch_offer", lambda: True)
    assert "Launch offer, ends" in client.get("/free-llm-api").text
    monkeypatch.setattr(dashboard, "fortanix_launch_offer", lambda: False)
    assert "Launch offer, ends" not in client.get("/free-llm-api").text


@pytest.mark.parametrize(
    ("microdollars", "label"),
    [(10_000, "1¢"), (47_000, "4.7¢"), (123_000, "12¢"), (1_000_000, "$1.00"), (2_500_000, "$2.50")],
)
def test_free_llm_api_cents_labels(microdollars: int, label: str) -> None:
    from trusted_router.dashboard import _cents_per_million

    assert _cents_per_million(microdollars) == label


@pytest.mark.parametrize(("floor_micro", "expected"), [(30_000, "3¢"), (None, None)])
def test_free_llm_api_price_claims_follow_the_live_table(
    client: TestClient, monkeypatch, floor_micro: int | None, expected: str | None
) -> None:
    from trusted_router import dashboard

    rows = [] if floor_micro is None else [
        {"id": "example/model", "input": expected, "output": expected, "offer": None, "floor_micro": floor_micro}
    ]
    monkeypatch.setattr(dashboard, "free_llm_api_models", lambda: rows)
    body = client.get("/free-llm-api").text
    # The phone header line never quotes a price, whatever the table says.
    assert "Free starter credit. No card required." in body
    assert "then models from" not in body
    assert "1¢ per million tokens through" not in body
    if expected is None:
        assert "models start at" not in body
        assert "Cheapest models today" not in body
    else:
        assert f"models start at {expected} per million tokens" in body
        assert f"cheapest models cost {expected} per million tokens" in body


def test_security_page_describes_broadcast_and_router_license(client: TestClient) -> None:
    response = client.get("/security")
    assert response.status_code == 200
    assert "gateway excludes prompts and outputs from those exports" in response.text
    assert "Apache License 2.0" in response.text
    assert "send content through the attested gateway to its own" not in response.text
