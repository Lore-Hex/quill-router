from __future__ import annotations

import ast
import json

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS, Model
from trusted_router.seo_catalog import _select_models

PATH = '/uncensored-ai-models'
DEEPSEEK = '/abliterated-deepseek'
EDITIONS = {
    'heabsy': 'qwen38-unc',
    'lebrel': 'deepseek-v4.1-flash-uncensored',
    'openuncensored': 'deepseek-v4.1-flash-1214-uncensored',
    'refuseless': 'glm-5.3-flash-abliterated',
}


def test_live_editions_link_both_ways(client: TestClient) -> None:
    for guide in (PATH, DEEPSEEK):
        page = BeautifulSoup(client.get(guide).text, 'html.parser')
        features = page.select_one('#open-editions')
        assert features and 'Open' in features.get_text() and 'Credits' in features.get_text()
        maple = page.select_one('tr.seo-row:has(a[href="/models/benthecarman/deepseek-v4.1-flash-1214-uncensored"])')
        assert maple and maple.select_one('.seo-row-meta .seo-chip-trusted')
        for provider, edition in EDITIONS.items():
            included = guide == PATH or 'deepseek' in edition
            for path in (f'/models/{provider}/{edition}', f'/providers/{provider}'):
                links = features.select(f'a[href="{path}"]')
                assert bool(links) == included, (guide, path)
                if not included:
                    continue
                assert page.select_one(f'.seo-evidence-table a[href="{path}"]')
                if path.startswith('/models/'):
                    row = page.select_one(f'tr.seo-row:has(a[href="{path}"])')
                    assert row and row.select_one('.seo-row-meta .seo-open') and not row.select('.seo-chip')
                response = client.get(path, follow_redirects=False)
                assert response.status_code == 200
                detail = BeautifulSoup(response.text, 'html.parser')
                assert detail.select_one(f'main a[href="{guide}"]'), (path, guide)


def test_guides_keep_all_routable_variants_not_provider_substrings(monkeypatch: pytest.MonkeyPatch) -> None:
    def model(slug: str) -> Model:
        return Model(id=f'openuncensored/{slug}', name=slug, provider='openuncensored', context_length=8192)

    live = [model(f'deepseek-{i}-uncensored') for i in range(32)]
    models = [*live, model('deepseek-regular'), model('deepseek-retired-abliterated')]
    monkeypatch.setattr('trusted_router.seo_catalog.endpoints_for_model',
                        lambda mid: [] if 'retired' in mid else [object()])
    for guide in (PATH, DEEPSEEK):
        rows = _select_models(guide[1:], models, measured_by_model={})
        assert sorted(m.id for m in rows) == sorted(m.id for m in live)


def test_disabled_edition_is_not_advertised(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import seo_catalog

    endpoints = seo_catalog.endpoints_for_model
    mid = 'lebrel/' + EDITIONS['lebrel']
    monkeypatch.setattr(seo_catalog, 'endpoints_for_model', lambda m: [] if m == mid else endpoints(m))
    for guide in (PATH, DEEPSEEK):
        page = BeautifulSoup(client.get(guide).text, 'html.parser')
        assert not page.select(f'main a[href="/models/{mid}"]')
        assert not page.select('main a[href="/providers/lebrel"]')


def test_uncensored_guide_is_discoverable_and_indexable(client: TestClient) -> None:
    response = client.get(PATH)
    assert response.status_code == 200
    assert client.head(PATH).status_code == 200
    page = BeautifulSoup(response.text, 'html.parser')
    canonical = page.find('link', rel='canonical')
    assert canonical is not None and canonical['href'] == f'https://trustedrouter.com{PATH}'
    assert len(page.find_all('h1')) == 1
    for script in page.find_all('script', type='application/ld+json'):
        json.loads(script.string or '')
    for source in ['/sitemap-core.xml', '/llms.txt', '/resources', '/abliterated-deepseek']:
        assert PATH in client.get(source).text
    assert 'start with free starter credit' in page.get_text()
    assert 'token volume depends on model pricing and input/output usage' in page.get_text()
    assert page.select_one('[data-signin-mode="signup"]') is not None


def test_uncensored_guide_lists_the_whole_family_once_near_the_top(client: TestClient) -> None:
    page = BeautifulSoup(client.get(PATH).text, 'html.parser')
    tables = page.select('.seo-evidence-table')
    assert len(tables) == 1
    listed = {code.get_text() for code in tables[0].select('tbody td:first-child code')}
    # More than the six rows other guides show, and both names for the family.
    assert len(listed) > 6
    assert any('uncensored' in model_id for model_id in listed)
    assert any('abliterat' in model_id for model_id in listed)
    assert listed <= set(MODELS)
    # The table comes before the hand-picked starting points.
    order = [section.get('aria-label') or section.get('aria-labelledby') for section in page.select('main > section')]
    assert order.index('seo-evidence-heading') < order.index('Where to start')
    assert page.select_one('a[href="#seo-evidence-heading"]') is not None


def test_guides_sign_up_from_the_bar_not_the_header(client: TestClient) -> None:
    for path in (PATH, DEEPSEEK):
        page = BeautifulSoup(client.get(path).text, 'html.parser')
        header = page.select_one('.page-header')
        assert header is not None and not header.select('button, .btn'), path
        bar = page.select_one('[data-md-bar]')
        assert bar is not None and bar.has_attr('hidden'), path
        button = bar.select_one('button')
        assert button is not None and button.get_text(strip=True) == 'Start building'
        assert button['data-action'] == 'open-signin' and button['data-signin-mode'] == 'signup'
        assert button['data-track-element'] == 'model_bar'
        # What the bar waits for and hides beside must exist on the page.
        for key in ('data-md-bar-after', 'data-md-bar-hide-on'):
            for selector in str(bar[key]).split(', '):
                assert page.select_one(selector), (path, selector)
    other = BeautifulSoup(client.get('/deepseek-api-privacy').text, 'html.parser')
    assert not other.select('[data-md-bar]')


def test_deepseek_guide_carries_the_sdk_examples(client: TestClient) -> None:
    page = BeautifulSoup(client.get('/abliterated-deepseek').text, 'html.parser')
    assert page.select_one('#sdk-examples #javascript pre code') is not None
    assert BeautifulSoup(client.get(PATH).text, 'html.parser').select_one('a[href="/abliterated-deepseek#sdk-examples"]')


def test_deepseek_python_example_preserves_route_requirements(client: TestClient) -> None:
    page = BeautifulSoup(client.get('/abliterated-deepseek').text, 'html.parser')
    snippet = page.select_one('#python pre code')
    assert snippet is not None
    tree = ast.parse(snippet.get_text())
    call = next(node for node in ast.walk(tree) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == 'create')
    args = {keyword.arg: ast.literal_eval(keyword.value) for keyword in call.keywords}
    assert args['model'] == 'benthecarman/deepseek-v4.1-flash-1214-uncensored'
    assert args['extra_body']['provider'] == {
        'only': ['maple'], 'allow_fallbacks': False, 'min_privacy': 'confidential',
    }
