from __future__ import annotations

import json
import re
from collections.abc import Mapping

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog import META_MODEL_IDS, MODELS, endpoints_for_model, is_publicly_listed
from trusted_router.catalog_aliases import MODEL_LISTING_ALIASES
from trusted_router.dashboard import PUBLIC_PAGES
from trusted_router.homepage import public_catalog_claim
from trusted_router.seo_catalog import _PAGE_FOCUS_TERMS, seo_catalog_evidence


def test_every_dedicated_seo_page_renders_current_catalog_evidence(
    client: TestClient,
) -> None:
    seo_pages = [
        key for key, page in PUBLIC_PAGES.items() if page.template.startswith("public/seo_")
    ]
    assert seo_pages
    for page_key in seo_pages:
        response = client.get(f"/{page_key}")
        assert response.status_code == 200, page_key
        evidence = BeautifulSoup(response.text, "html.parser").select_one(
            'section[aria-labelledby="seo-evidence-heading"]'
        )
        assert evidence is not None, page_key
        heading = evidence.select_one("h2")
        assert heading is not None, page_key
        if page_key == "openrouter-alternative":
            assert heading.get_text(strip=True) == "Current models, routes, prices, and privacy."
            assert evidence.select_one(".eyebrow") is None
        else:
            assert "Live catalog evidence" in evidence.get_text(), page_key
        assert public_catalog_claim() in evidence.get_text(), page_key
        assert "100+ providers" in evidence.get_text(), page_key
        assert evidence.select_one(".seo-evidence-table tbody tr") is not None, page_key
        assert "/static/provider-logos/" in str(evidence), page_key


def test_seo_evidence_uses_consistent_catalog_claims(client: TestClient) -> None:
    response = client.get("/openai-compatible-llm-api")
    assert response.status_code == 200
    assert f"<strong>{public_catalog_claim()}</strong><span>public catalog</span>" in response.text
    assert "<strong>100+ providers</strong><span>catalog coverage</span>" in response.text
    assert "<span>configured routes</span>" not in response.text


def test_seo_counts_alias_routes_once_under_the_canonical_model() -> None:
    public_ids = {
        model.id for model in MODELS.values()
        if model.id not in META_MODEL_IDS and is_publicly_listed(model)
    }
    aliases = {
        alias for alias, canonical in MODEL_LISTING_ALIASES.items()
        if alias in public_ids and canonical in public_ids
    }
    assert aliases
    evidence = seo_catalog_evidence("openai-compatible-llm-api", test_mode=True)
    assert evidence["model_count"] == len(public_ids - aliases)
    assert evidence["route_count"] == sum(
        len(endpoints_for_model(model_id)) for model_id in public_ids - aliases
    )


def test_focused_seo_pages_show_relevant_current_models(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A focused page leads with a catalog model that matches its focus terms.
    # Which one leads follows measured traffic and route counts, so one
    # matching model per page is carried here on a fixture route.
    for model_id, host in (
        ("moonshotai/kimi-k2.7-code", "kimi"),
        ("z-ai/glm-5.2", "zai"),
        ("google/gemini-3.6-flash", "google-ai-studio"),
    ):
        serve_on_fixture_route(monkeypatch, model_id, host, author=host)
    for page_key in ("kimi-k2-api", "glm-5-api", "gemini-flash-alternative"):
        leading = seo_catalog_evidence(page_key, test_mode=True)["models"][0]
        assert any(
            term in f"{leading['id']} {leading['name']}".lower()
            for term in _PAGE_FOCUS_TERMS[page_key]
        ), (page_key, leading["id"])
        assert str(leading["id"]).lower() in client.get(f"/{page_key}").text.lower(), page_key


def test_visible_featured_models_match_item_list_structured_data(
    client: TestClient,
) -> None:
    response = client.get("/kimi-k2-api")
    match = re.search(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>',
        response.text,
        re.DOTALL,
    )
    assert match is not None
    payload = json.loads(match.group(1))
    graph = payload["@graph"]
    item_list = next(
        node
        for node in graph
        if node.get("@type") == "ItemList"
        and node.get("name") == "Featured TrustedRouter model routes"
    )
    assert item_list["numberOfItems"] == len(item_list["itemListElement"])
    for item in item_list["itemListElement"]:
        assert item["name"] in response.text
        assert item["url"].removeprefix("https://trustedrouter.com") in response.text


def test_seo_measurements_use_cached_snapshot_shape(
    monkeypatch,
) -> None:
    snapshot: dict[str, object] = {
        "generated_at": "2026-08-02T12:00:00Z",
        "total_samples": 37,
        "provider_count": 1,
        "providers": [
            {
                "provider": "minimax",
                "sample_count": 37,
                "provider_availability": 0.99,
                "p50_ttft_ms": 123,
                "p50_tokens_per_second": 88.5,
            }
        ],
        "models": [
            {
                "model": "minimax/minimax-m3",
                "provider": "minimax",
                "sample_count": 37,
                "provider_availability": 0.99,
                "p50_ttft_ms": 123,
                "p50_tokens_per_second": 88.5,
            }
        ],
    }
    monkeypatch.setattr(
        "trusted_router.seo_catalog.measured_snapshot",
        lambda **_kwargs: snapshot,
    )

    evidence = seo_catalog_evidence("minimax-m3-api")
    models = evidence["models"]
    assert isinstance(models, list)
    minimax = next(
        row for row in models if isinstance(row, Mapping) and row.get("id") == "minimax/minimax-m3"
    )
    assert minimax["p50_ttft_ms"] == 123
    assert minimax["p50_tokens_per_second"] == 88.5
    assert minimax["availability"] == 0.99
    assert minimax["sample_count"] == 37


def test_model_guides_do_not_backfill_unrelated_models_or_providers() -> None:
    from trusted_router.seo_catalog import _MODEL_PAGE_LABELS

    for page_key, label in _MODEL_PAGE_LABELS.items():
        evidence = seo_catalog_evidence(page_key, test_mode=True)
        assert evidence['focus_label'] == label
        models = evidence['models']
        assert models, page_key
        for row in models:
            assert any(term in f"{row['id']} {row['name']}".lower()
                       for term in _PAGE_FOCUS_TERMS[page_key]), (page_key, row['id'])
        serving_providers = {
            endpoint.provider for row in models for endpoint in endpoints_for_model(row['id'])
        }
        assert {row['slug'] for row in evidence['providers']} <= serving_providers, page_key


def test_sparse_model_guide_and_empty_family_keep_their_topic(monkeypatch) -> None:
    from trusted_router.catalog import Model
    from trusted_router.seo_catalog import _select_models

    wanted = Model(id='openai/gpt-oss-120b', name='GPT-OSS 120B', provider='openai', context_length=8192)
    unrelated = Model(id='anthropic/claude-opus-4.8', name='Claude Opus 4.8', provider='anthropic', context_length=8192)
    monkeypatch.setattr('trusted_router.seo_catalog.endpoints_for_model', lambda _: [])
    assert _select_models('gpt-oss-120b-api', [wanted, unrelated], measured_by_model={}) == [wanted]
    assert _select_models('gpt-oss-120b-api', [unrelated], measured_by_model={}) == []
    assert unrelated in _select_models('best-llm-router', [wanted, unrelated], measured_by_model={})


def test_empty_model_evidence_links_to_catalog_without_implying_availability(client, monkeypatch) -> None:
    monkeypatch.setattr('trusted_router.seo_catalog.MODELS', {})
    response = client.get('/abliterated-deepseek')
    evidence = BeautifulSoup(response.text, 'html.parser').select_one('.seo-evidence')
    assert response.status_code == 200
    assert evidence is not None
    assert 'No matching models are currently listed' in evidence.get_text()
    assert evidence.select_one('a[href="/models"]') is not None
    assert evidence.select_one('.seo-provider-row') is None


def test_agent_indexes_link_to_canonical_uncensored_deepseek_guide(client) -> None:
    for path in ('/llms.txt', '/docs/llms.txt'):
        response = client.get(path)
        assert response.status_code == 200
        assert 'https://trustedrouter.com/abliterated-deepseek' in response.text
        assert 'uncensored DeepSeek' in response.text


def test_guide_pages_stack_catalog_rows_with_one_privacy_chip(client: TestClient) -> None:
    """Guide pages: each model row carries one privacy marker, a short price
    and a toggle for its detail row; related providers use the same marker;
    questions use the comparison pages' list."""
    response = client.get("/uncensored-ai-models")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    evidence = page.select_one('section[aria-labelledby="seo-evidence-heading"]')
    assert evidence is not None
    assert "seo-evidence-stacked" in evidence["class"]

    rows = evidence.select("tr.seo-row")
    assert rows
    for row in rows:
        meta = row.select_one(".seo-row-meta")
        assert meta is not None
        assert len(meta.select(".seo-chip, .seo-open")) == 1
        price = meta.select_one(".seo-row-price")
        if price is not None:
            assert [unit.get_text() for unit in price.select(".seo-price-unit")][:1] == ["in"]
        toggle = row.select_one("button.seo-toggle")
        assert toggle is not None
        detail = evidence.select_one(f"#{toggle['aria-controls']}")
        assert detail is not None and "seo-row-detail" in detail["class"]
        assert detail.select_one(".compare-id code") is not None

    providers = evidence.select(".seo-provider-row")
    assert providers
    for provider in providers:
        assert len(provider.select(".seo-provider-meta .seo-chip, .seo-provider-meta .seo-open")) == 1
        assert provider.select_one(".provider-identity-copy small") is None

    assert page.select_one(".faq-panel") is None
    assert page.select_one("section.compare-section") is not None
    assert "/static/seo-evidence.js" in response.text
