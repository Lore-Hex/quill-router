from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.pinned_manifests import TINFOIL_DEEPSEEK_V4_1_FLASH, serve_manifest_rows
from trusted_router import token_exchange as exchange
from trusted_router.catalog import endpoints_for_model
from trusted_router.catalog_data import DEEPSEEK_V4_1_FLASH_1017_MODEL_ID, ModelEndpoint
from trusted_router.provider_lifecycle import LIFECYCLE_CLOCK_OVERRIDE_ENV


@pytest.fixture
def before_1017_retired(monkeypatch):
    # Tinfoil stopped serving 1017 on 2026-12-28; the label rule is tested
    # with the clock on a day it was still sold.
    monkeypatch.setenv(LIFECYCLE_CLOCK_OVERRIDE_ENV, '2026-12-27T00:00:00+00:00')


@pytest.fixture
def confidential_endpoint():
    # Unit-test the selection contract independently of provider retirements.
    # The parity tests below still verify every actually published route.
    return ModelEndpoint(
        id='test/model@tinfoil/prepaid', model_id='test/model',
        provider='tinfoil', usage_type='Credits',
    )


def test_prices_are_exact_named_credit_route(monkeypatch, confidential_endpoint):
    source = confidential_endpoint
    named = replace(source, prompt_price_microdollars_per_million_tokens=73850,
                    completion_price_microdollars_per_million_tokens=253200)
    cheaper = replace(named, provider='openai', prompt_price_microdollars_per_million_tokens=1)
    byok = replace(named, usage_type='BYOK', prompt_price_microdollars_per_million_tokens=0)
    monkeypatch.setattr(exchange, 'endpoints_for_model', lambda _: [cheaper, byok, named])
    rows = exchange.confidential_prices()
    assert len(rows) == 3
    assert all(r['input'] == '0.07385' and r['output'] == '0.2532' for r in rows)
    assert all(r['endpoint_id'] == named.id for r in rows)


def test_catalog_parity():
    for row in exchange.confidential_prices():
        endpoint = next(e for e in endpoints_for_model(row['model']) if e.id == row['endpoint_id'])
        assert Decimal(row['input']) * 1_000_000 == endpoint.prompt_price_microdollars_per_million_tokens
        assert Decimal(row['output']) * 1_000_000 == endpoint.completion_price_microdollars_per_million_tokens


@pytest.mark.usefixtures('before_1017_retired')
def test_1017_is_first_using_the_existing_confidential_route(monkeypatch, confidential_endpoint):
    assert exchange.MODELS[0] == ('deepseek/deepseek-v4.1-flash', 'DeepSeek V4.1 Flash')
    monkeypatch.setattr(exchange, 'endpoints_for_model', lambda _: [confidential_endpoint])
    rows = exchange.confidential_prices()
    assert rows[0]['model'] == 'deepseek/deepseek-v4.1-flash'
    assert rows[0]['label'] == 'DeepSeek V4.1 Flash 1017'
    assert rows[0]['provider'] == 'tinfoil'
    assert rows[0]['source'].endswith('/deepseek/deepseek-v4.1-flash#provider-tinfoil')


@pytest.mark.usefixtures('before_1017_retired')
@pytest.mark.parametrize('state', ['absent', 'byok', 'other-provider', 'non-confidential', 'non-e2ee'])
def test_deepseek_label_tracks_tinfoil_1017_credit_route(monkeypatch, state):
    base = 'deepseek/deepseek-v4.1-flash'
    dated = DEEPSEEK_V4_1_FLASH_1017_MODEL_ID
    drop_routes(monkeypatch, base)
    drop_routes(monkeypatch, dated)
    serve_on_fixture_route(
        monkeypatch, base, 'tinfoil', author='deepseek',
        prompt_price_microdollars_per_million_tokens=633_000,
        completion_price_microdollars_per_million_tokens=1_529_750,
    )
    before = exchange.confidential_prices()
    initial = next(r for r in before if r['model'] == base)
    assert initial['label'] == 'DeepSeek V4.1 Flash'

    serve_on_fixture_route(monkeypatch, dated, 'tinfoil', author='deepseek')
    after = exchange.confidential_prices()
    with_1017 = next(r for r in after if r['model'] == base)
    assert with_1017 == {**initial, 'label': 'DeepSeek V4.1 Flash 1017'}
    assert [r for r in after if r['model'] != base] == [r for r in before if r['model'] != base]
    assert with_1017['input'] == '0.633'
    assert with_1017['output'] == '1.52975'

    drop_routes(monkeypatch, dated)
    if state == 'byok':
        serve_on_fixture_route(
            monkeypatch, dated, 'tinfoil', author='deepseek', usage_type='BYOK',
        )
    elif state == 'other-provider':
        # Passes both privacy checks, so only the provider filter rejects it.
        serve_on_fixture_route(monkeypatch, dated, 'novita', author='deepseek')
        for name in ('endpoint_confidential_compute', 'endpoint_e2ee'):
            real = getattr(exchange, name)
            monkeypatch.setattr(exchange, name, lambda e, real=real: e.model_id == dated or real(e))
    elif state == 'non-confidential':
        serve_on_fixture_route(monkeypatch, dated, 'tinfoil', author='deepseek')
        real_confidential = exchange.endpoint_confidential_compute
        monkeypatch.setattr(
            exchange, 'endpoint_confidential_compute',
            lambda e: e.model_id != dated and real_confidential(e),
        )
    elif state == 'non-e2ee':
        serve_on_fixture_route(monkeypatch, dated, 'tinfoil', author='deepseek')
        monkeypatch.setattr(exchange, 'endpoint_e2ee', lambda e: e.model_id != dated)

    assert exchange.confidential_prices() == before


@pytest.mark.usefixtures('before_1017_retired')
@pytest.mark.parametrize('state', ['held', 'absent'])
def test_deepseek_label_drops_1017_when_manifest_row_is_held(monkeypatch, tmp_path, state):
    base = 'deepseek/deepseek-v4.1-flash'
    dated = DEEPSEEK_V4_1_FLASH_1017_MODEL_ID
    dated_row = {
        **TINFOIL_DEEPSEEK_V4_1_FLASH,
        'id': dated,
        'title': dated,
        'display_name': 'DeepSeek V4.1 Flash 1017',
    }
    drop_routes(monkeypatch, base)
    drop_routes(monkeypatch, dated)
    serve_manifest_rows(
        monkeypatch, tmp_path / 'both', 'tinfoil', [TINFOIL_DEEPSEEK_V4_1_FLASH, dated_row],
    )
    with_1017 = next(r for r in exchange.confidential_prices() if r['model'] == base)
    assert with_1017['label'] == 'DeepSeek V4.1 Flash 1017'
    assert with_1017['endpoint_id'] == f'{base}@tinfoil/prepaid'
    assert with_1017['input'] == '0.68575'
    assert with_1017['output'] == '1.52975'

    drop_routes(monkeypatch, base)
    drop_routes(monkeypatch, dated)
    rows = [TINFOIL_DEEPSEEK_V4_1_FLASH]
    if state == 'held':
        rows.append({**dated_row, 'routable': False, 'routable_reason': 'upstream-revision-unconfirmed'})
    serve_manifest_rows(monkeypatch, tmp_path / state, 'tinfoil', rows)
    without_1017 = next(r for r in exchange.confidential_prices() if r['model'] == base)
    assert without_1017 == {**with_1017, 'label': 'DeepSeek V4.1 Flash'}


def test_missing_ambiguous_or_nonconfidential_route_has_no_fallback(monkeypatch, confidential_endpoint):
    source = confidential_endpoint
    for routes in ([], [source, source]):
        monkeypatch.setattr(exchange, 'endpoints_for_model', lambda _, rows=routes: rows)
        assert exchange.confidential_prices() == []
    monkeypatch.setattr(exchange, 'endpoints_for_model', lambda _: [source])
    monkeypatch.setattr(exchange, 'endpoint_e2ee', lambda _: False)
    assert exchange.confidential_prices() == []


def test_failed_source_never_reuses_prior_data(monkeypatch):
    component = dict(id='canonical_api', last_checked_at='2026-09-28T00:00:00Z')
    monkeypatch.setattr(exchange, '_get', lambda client, url: {'data': {'components': [component]}})
    assert exchange.exchange_evidence('new-york')['components'] == [component]
    monkeypatch.setattr(exchange, '_get', lambda client, url: None)
    failed = exchange.exchange_evidence('new-york')
    assert failed['components'] == []
    assert failed['attestation_check'] is None
    assert failed['release'] is None


def test_get_handles_http_errors_and_invalid_json():
    for response in (httpx.Response(503), httpx.Response(200, content=b'not json')):
        with httpx.Client(transport=httpx.MockTransport(lambda _, result=response: result)) as client:
            assert exchange._get(client, 'https://example.test/status.json') is None


def test_profiles_only_expose_source_components(monkeypatch):
    components = [dict(id=k) for k in ('canonical_api', 'us_east4_regional_api',
                                      'eu_regional_api', 'uaenorth_gateway', 'attestation')]
    monkeypatch.setattr(exchange, '_get', lambda client, url: {'data': {'components': components}})
    for profile, regional in (('new-york', 'us_east4_regional_api'),
                              ('europe', 'eu_regional_api'), ('dubai', 'uaenorth_gateway'),
                              ('shared-gcp', None)):
        result = exchange.exchange_evidence(profile)
        assert {c['id'] for c in result['components']} == ({'canonical_api', regional} if regional else {'canonical_api'})
        assert result['attestation_check']['id'] == 'attestation'
        assert 'model_inference' not in str(result['components'])


def test_malformed_status_and_embedded_release_fail_closed(monkeypatch):
    for invalid in ({'data': []}, {'data': {'components': None}}, {'data': {'components': [None]}}):
        monkeypatch.setattr(exchange, '_get', lambda client, url, data=invalid: (
            data if url.endswith('status.json') else {'release_metadata_status': 'embedded'}))
        payload = exchange.exchange_evidence('new-york')
        assert payload['components'] == []
        assert payload['release'] is None


def test_public_feed_cache_expires_without_stale_fallback(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from trusted_router.config import Settings
    from trusted_router.routes import public

    app = FastAPI()
    public.register_public_routes(app, Settings(environment='local', storage_backend='memory'))
    monkeypatch.setattr(public, '_STATUS_RESPONSE_CACHE', public.OrderedDict())
    monkeypatch.setattr(public, 'exchange_evidence', lambda _: {'components': [{'id': 'canonical_api'}]})
    with TestClient(app) as client:
        url = '/token-exchange/evidence/new-york.json'
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['access-control-allow-origin'] == '*'
        assert response.json()['components']
        cached = public._STATUS_RESPONSE_CACHE['exchange:evidence:new-york']
        public._STATUS_RESPONSE_CACHE['exchange:evidence:new-york'] = replace(
            cached, cached_at=cached.cached_at - 61)
        monkeypatch.setattr(public, 'exchange_evidence', lambda _: {'components': []})
        assert client.get(url).json()['components'] == []
        assert client.get('/token-exchange/evidence/not-a-profile.json').status_code == 404


def test_prices_link_to_the_exact_rendered_tinfoil_row():
    from bs4 import BeautifulSoup

    from trusted_router.config import Settings
    from trusted_router.dashboard import public_model_detail_html

    for quote in exchange.confidential_prices():
        page = public_model_detail_html(Settings(environment='test'), quote['model'])
        assert page is not None
        row = BeautifulSoup(page, 'html.parser').select_one('#provider-tinfoil')
        assert row is not None
        # The row shows rounded prices; its detail row, which the same link
        # opens, carries the exact per-1M prices the exchange quotes.
        detail = row.find_next_sibling('tr')
        assert detail is not None and 'md-provider-detail' in (detail.get('class') or [])
        text = row.get_text(' ', strip=True) + ' ' + detail.get_text(' ', strip=True)
        assert '$' + quote['input'] + '/1M' in text
        assert '$' + quote['output'] + '/1M' in text
        assert quote['source'].endswith('#provider-tinfoil')
