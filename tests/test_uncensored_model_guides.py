from __future__ import annotations

import ast
import json

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS

PATH = '/uncensored-ai-models'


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


def test_only_the_uncensored_guides_have_a_signup_button_in_the_header(client: TestClient) -> None:
    for path in (PATH, '/abliterated-deepseek'):
        header = BeautifulSoup(client.get(path).text, 'html.parser').select_one('.page-header')
        assert header is not None
        buttons = header.select('button')
        assert [button.get_text(strip=True) for button in buttons] == ['Start building'], path
        assert buttons[0]['data-action'] == 'open-signin' and buttons[0]['data-signin-mode'] == 'signup'
        assert buttons[0]['data-track-element'] == 'hero'
    response = client.get('/deepseek-api-privacy')
    assert response.status_code == 200
    other = BeautifulSoup(response.text, 'html.parser').select_one('.page-header')
    assert other is not None and not other.select('button')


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
