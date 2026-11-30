"""Automatic rewards require a completed purchase, not support adjustments."""
import datetime as dt

import pytest

from scripts.set_lifetime_topup import main as set_support_topup
from tests.test_social_rewards import _account, _pay, _post
from trusted_router.storage import STORE
from trusted_router.storage_models import CreditProvenance
from trusted_router.typed_balance import live_credit_summary


@pytest.mark.parametrize('source', ['support_override', 'counted_support_grant'])
def test_nonpayment_support_operations_cannot_unlock_automatic_popup(source):
    client, account, _ = _account(paid=False)
    assert not client.get('/console/social-rewards').json()['eligible']
    if source == 'support_override':
        assert set_support_topup([
            '--user-id', account.user.id, '--amount-dollars', '25',
            '--event-id', 'audit-support-override',
        ], store=STORE) == 0
        assert live_credit_summary(account.workspace.id)['total_credits'] == 30_000
    else:
        assert STORE.credit_workspace_typed_direct(
            account.workspace.id, 1_000_000, 'audit-support-grant',
            provenance=CreditProvenance(
                source='grant', provider='operator', external_ref=None,
                occurred_at=dt.datetime.now(dt.UTC),
            ),
            lifetime_topup_user_id=account.user.id,
        )
    offer = client.get('/console/social-rewards').json()
    assert offer['eligible'] and not offer['purchase_complete']
    assert not _post(client, 'shown').json()['show_now']


def test_payment_to_another_workspace_cannot_open_popup_here():
    client, account, _ = _account(paid=False)
    other = STORE.create_workspace(account.user.id, 'Other')
    _pay(account.user.id, other.id)
    assert live_credit_summary(account.workspace.id)['total_credits'] == 30_000
    assert client.get('/console/social-rewards').json()['eligible']
    assert not _post(client, 'shown').json()['show_now']


@pytest.mark.parametrize('method,service,source', [
    ('card', 'create_checkout_session', 'checkout'),
    ('ach', 'create_checkout_session', 'checkout'),
    ('stablecoin', 'create_checkout_session', 'checkout'),
    ('paypal', 'create_paypal_checkout_session', 'capture'),
    ('adyen', 'create_adyen_checkout_session', 'authorisation'),
])
def test_checkout_sets_session_and_workspace_bound_purchase_context(monkeypatch, method, service, source):
    from trusted_router.rewards_checkout import COOKIE, checkout_started_at

    client, account, _ = _account(paid=False, activated=False)
    client.cookies.delete(COOKIE)
    data = {'url': 'https://checkout.example/test'}
    if method == 'adyen':
        data = dict(mode='adyen', client_key='test', environment='test', id='session',
                    session_data='test', amount_microdollars=25_000_000,
                    processing_fee_microdollars=800_000, total_microdollars=25_800_000)
    monkeypatch.setattr(f'trusted_router.routes.console.credits.{service}', lambda **kwargs: data)
    response = client.post('/console/credits/checkout',
                           data={'amount': '25', 'payment_method': method}, follow_redirects=False)
    assert response.status_code == (200 if method == 'adyen' else 303)
    assert 'HttpOnly' in response.headers['set-cookie']
    token = client.cookies.get(COOKIE)
    session = STORE.get_auth_session_by_raw(client.cookies.get('tr_session'))
    assert checkout_started_at(session, account.workspace.id, token) is not None
    assert checkout_started_at(session, 'another-workspace', token) is None
    assert not client.get('/console/social-rewards').json()['purchase_complete']
    assert _post(client, 'shown').status_code == 403
    STORE.credit_workspace_typed_direct(
        account.workspace.id, 25_000_000, 'purchase-payment',
        provenance=CreditProvenance(source, 'stripe' if source == 'checkout' else method,
                                    'pi_payment' if source == 'checkout' else 'payment-ref', dt.datetime.now(dt.UTC)),
        payment_amount_microdollars=25_000_000, currency='USD', lifetime_topup_user_id=account.user.id,
    )
    assert client.get('/console/social-rewards').json()['purchase_complete']
    assert _post(client, 'shown').json()['show_now']
    assert not _post(client, 'shown').json()['show_now']


@pytest.mark.parametrize('query', ['checkout=cancel', 'error=checkout_unavailable', 'error=paypal_capture_failed'])
def test_canceled_or_failed_checkout_clears_purchase_context(query):
    from trusted_router.rewards_checkout import COOKIE

    client, _, _ = _account()
    assert client.cookies.get(COOKIE)
    response = client.get('/console/credits?' + query)
    assert response.status_code == 200
    assert f'{COOKIE}=""' in response.headers.get('set-cookie', '')


def test_automatic_refill_is_not_an_interactive_purchase():
    client, account, _ = _account(paid=False)
    STORE.credit_workspace_typed_direct(
        account.workspace.id, 1_000_000, 'automatic-refill',
        provenance=CreditProvenance('auto_refill', 'stripe', 'pi_refill', dt.datetime.now(dt.UTC)),
        payment_amount_microdollars=1_000_000, currency='USD', lifetime_topup_user_id=account.user.id,
    )
    assert not client.get('/console/social-rewards').json()['purchase_complete']
    assert not _post(client, 'shown').json()['show_now']
