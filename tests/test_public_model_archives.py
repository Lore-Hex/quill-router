import pytest
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS
from trusted_router.config import Settings
from trusted_router.main import create_app


def test_removed_model_history_and_retired_pricing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = "inception/mercury-2.5"
    monkeypatch.delitem(MODELS, old, raising=False)
    path = f"/models/{old}"
    page = client.get(path)
    assert page.status_code == 200
    assert f'rel="canonical" href="https://trustedrouter.com{path}"' in page.text
    assert "catalog recorded a route removal" in page.text
    assert "inception" in page.text
    assert f"/v1/models/changes?model={old}" in page.text
    response = client.head(path + "/pricing", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == path


def test_archived_comparison_requires_reviewed_partner(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = "qwen/qwen3-max"
    monkeypatch.delitem(MODELS, old, raising=False)
    other = "openai/gpt-oss-120b"
    path = f"/compare/models/{other}/vs/{old}"
    page = client.get(path)
    assert page.status_code == 200
    assert f'rel="canonical" href="https://trustedrouter.com{path}"' in page.text
    assert old in page.text and other in page.text
    response = client.get(f"/compare/models/{old}/vs/{other}", follow_redirects=False)
    assert response.headers["location"] == path
    assert client.get(f"/compare/models/{old}/vs/unknown/model").status_code == 404
    assert client.get("/models/trustedrouter/fortanix-test/performance").status_code == 404


@pytest.mark.parametrize(("old", "new"), [
    ("/blog/models-we-have-not-verified", "/blog/you-are-a-model-provider"),
    ("/blog/sign-in-with-trustedrouter-slopnazi", "/blog/sign-in-with-trustedrouter"),
])
def test_renamed_blog_post_redirects_to_article(client: TestClient, old: str, new: str) -> None:
    response = client.get(old, follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == new
    assert client.get(new).status_code == 200


def test_documented_delisting_and_live_model_precedence(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from trusted_router.public_model_history import model_history

    model_id = "amd/llama-3.3-70b-instruct-fp8-kv"
    monkeypatch.delitem(MODELS, model_id, raising=False)
    archive = model_history(model_id)
    assert archive and archive.providers == ("makora",)
    assert archive.removed == "2026-07-21"
    # A removal date with no named successor is a stub: served, but kept out of search.
    assert not archive.replacements
    assert f"/models/{model_id}</loc>" not in client.get("/sitemap-models.xml").text
    assert '<meta name="robots" content="noindex,follow">' in client.get(f"/models/{model_id}").text
    monkeypatch.setitem(MODELS, model_id, replace(MODELS["openai/gpt-oss-120b"], id=model_id))
    assert model_history(model_id) is None


def test_search_visible_archive_links_from_both_models_and_sitemap(test_settings: Settings) -> None:
    from trusted_router.public_model_history import SEARCH_VISIBLE_PAIRS, visible_history_pairs

    client = TestClient(create_app(test_settings.model_copy(update={"rate_limit_enabled": False}), init_observability=False))
    pairs = visible_history_pairs()
    assert pairs
    xml = client.get("/sitemap-comparisons.xml").text
    for left, right in pairs:
        path = f"/compare/models/{left}/vs/{right}"
        canonical = f"https://trustedrouter.com{path}"
        assert xml.count(f"<loc>{canonical}</loc>") == 1
        page = client.get(path, follow_redirects=False)
        assert page.status_code == 200
        assert f'rel="canonical" href="{canonical}"' in page.text
        assert 'name="robots"' not in page.text
        if (left, right) in SEARCH_VISIBLE_PAIRS:
            assert "Which model can I call today?" in page.text
        assert 'name="robots"' not in page.text
        for mid in (left, right):
            assert f'href="{path}"' in client.get(f"/models/{mid}").text


def test_archive_naming_a_successor_stays_indexed_with_its_removal_date(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.public_model_history import model_history

    old = "inception/mercury-2.5"
    monkeypatch.delitem(MODELS, old, raising=False)
    archive = model_history(old)
    assert archive and archive.replacements
    page = client.get(f"/models/{old}")
    assert page.status_code == 200
    assert 'name="robots"' not in page.text
    xml = client.get("/sitemap-models.xml").text
    assert f"<loc>https://trustedrouter.com/models/{old}</loc><lastmod>{archive.removed}</lastmod>" in xml


def test_archived_pair_without_search_evidence_is_noindexed(client: TestClient) -> None:
    from trusted_router.public_model_history import (
        HISTORY_PAGES,
        SEARCH_CONSOLE_ARCHIVE_PAIRS,
        SEARCH_VISIBLE_PAIRS,
        model_history,
    )

    indexable_pairs = set(SEARCH_VISIBLE_PAIRS) | set(SEARCH_CONSOLE_ARCHIVE_PAIRS)
    left, right = next(
        (source, peer) for source, entry in HISTORY_PAGES.items() for peer in entry["compare"]
        if model_history(source) and peer in MODELS
        and (source, peer) not in indexable_pairs and (peer, source) not in indexable_pairs
    )
    page = client.get(f"/compare/models/{left}/vs/{right}")
    assert page.status_code == 200
    assert '<meta name="robots" content="noindex,follow">' in page.text
    xml = client.get("/sitemap-comparisons.xml").text
    assert f"{left}/vs/{right}</loc>" not in xml
    assert f"{right}/vs/{left}</loc>" not in xml


@pytest.mark.parametrize(
    ("path", "sitemap"),
    [
        ("/models/dealignai/deepseek-v4.1-flash-1017-uncensored-fp8", "/sitemap-models.xml"),
        (
            "/compare/models/google/gemma-4-uncensored/vs/z-ai/glm-5.3-flash",
            "/sitemap-comparisons.xml",
        ),
    ],
)
def test_archive_with_search_console_impressions_stays_indexable(
    client: TestClient, path: str, sitemap: str,
) -> None:
    page = client.get(path, follow_redirects=False)
    assert page.status_code == 200
    assert 'name="robots"' not in page.text
    assert f"<loc>https://trustedrouter.com{path}</loc>" in client.get(sitemap).text
