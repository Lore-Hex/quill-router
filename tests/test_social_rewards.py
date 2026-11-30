"""Authorization, cohort boundaries and uncertain-commit recovery for rewards."""
from __future__ import annotations

import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from trusted_router import storage_rate_limits
from trusted_router.acquisition import record_successful_api_call
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.oauth_provider import OAUTH_PROVIDERS, OAuthUserInfo
from trusted_router.rewards_checkout import COOKIE, checkout_token
from trusted_router.routes.oauth import _persist_login
from trusted_router.social_rewards import ACTIONS, campaign_enabled, claim
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_models import AcquisitionAttribution, CreditProvenance
from trusted_router.typed_balance import live_credit_summary


def _settings(**overrides) -> Settings:
    return Settings(**{
        "environment": "test", "social_rewards_enabled": True,
        "social_rewards_plane_id": "gcp-primary", "rate_limit_enabled": False,
        "social_rewards_youtube_url": "https://www.youtube.com/channel/test-fixture",
        **overrides,
    })


def _pay(user_id, workspace_id):
    assert STORE.credit_workspace_typed_direct(
        workspace_id, 1_000_000, "reward-test-payment",
        provenance=CreditProvenance(source="checkout", provider="stripe",
                                    external_ref="pi_test_rewards", occurred_at=dt.datetime.now(dt.UTC)),
        payment_amount_microdollars=1_000_000, currency="USD", lifetime_topup_user_id=user_id,
    )


def _account(settings=None, *, enrolled=True, activated=True, paid=True):
    settings = settings or _settings()
    app = create_app(settings, init_observability=False)
    client = TestClient(app, raise_server_exceptions=False)
    result = STORE.signup(
        email="rewards@gmail.com", trial_credit_microdollars=30_000,
        social_rewards_issuer="gcp-primary" if enrolled else None,
    )
    assert result is not None
    if paid:
        _pay(result.user.id, result.workspace.id)
    STORE.create_acquisition_attribution(AcquisitionAttribution(
        workspace_id=result.workspace.id, anonymous_id="", first_touch={}, last_touch={},
        signup_provider="google", starter_credit_microdollars=result.trial_credit_microdollars,
    ))
    if activated:
        record_successful_api_call(result.workspace.id, model="test", provider="test")
    token, _ = STORE.create_auth_session(
        user_id=result.user.id, workspace_id=result.workspace.id,
        provider="google", label="test", ttl_seconds=3600,
    )
    client.cookies.set("tr_session", token)
    session = STORE.get_auth_session_by_raw(token)
    client.cookies.set(COOKIE, checkout_token(session, result.workspace.id, int(time.time()) - 1))
    return client, result, settings


def _post(client, path="claim", **body):
    return client.post(f"/console/social-rewards/{path}", json=body,
                       headers={"Origin": "http://testserver"})


def test_only_a_paid_topup_unlocks_offer_and_claims():
    client, result, _ = _account(paid=False)
    # Also covers historical $0.15 balances: neither their amount nor API usage
    # is proof of payment. Other customers' top-ups don't count either.
    STORE.credit_workspace_once(result.workspace.id, 120_000, "promo")
    other = STORE.ensure_user("another-payer@example.com")
    STORE.add_lifetime_topup(other.id, 1_000_000, "other-payer-payment")
    offer = client.get("/console/social-rewards").json()
    assert not offer["eligible"] and not offer["actions"]
    assert _post(client, "shown").status_code == 403
    assert _post(client, action="github").status_code == 403
    assert live_credit_summary(result.workspace.id)["total_credits"] == 150_000
    assert not STORE.get_social_reward_enrollment(result.user.id).dismissed

    _pay(result.user.id, result.workspace.id)
    assert client.get("/console/social-rewards").json()["eligible"]
    assert _post(client, "shown").json()["show_now"]
    assert _post(client, action="github").json()["actions"][0]["claimed"]
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_180_000


def test_cannot_claim_when_payment_evidence_is_unavailable(monkeypatch):
    client, result, _ = _account(paid=False)

    def unavailable(*args, **kwargs):
        raise TimeoutError("billing read unavailable")

    monkeypatch.setattr(InMemoryStore, "get_lifetime_topup_microdollars", unavailable)
    assert not client.get("/console/social-rewards").is_success
    assert not _post(client, action="github").is_success
    assert live_credit_summary(result.workspace.id)["total_credits"] == 30_000


def test_claim_before_first_call_is_committed_once():
    client, result, _ = _account(activated=False)
    response = _post(client, action="github")
    assert response.status_code == 200
    assert "first_call_complete" not in response.json()
    assert response.json()["actions"][0]["claimed"] is True
    assert _post(client, action="github").status_code == 200
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_060_000


def test_console_keeps_rewards_in_credits_without_api_keys_invitation():
    client, result, _ = _account(activated=False)
    for path in ("/console/credits", "/console/welcome"):
        response = client.get(path)
        assert response.status_code == 200
        assert f'data-rewards-user="{result.user.id}"' in response.text
    page = client.get("/console/api-keys").text
    assert "data-rewards-user" not in page
    assert "data-rewards-key-card" not in page
    assert "Earn API credit for a follow" not in page
    assert "data-rewards-open" in client.get("/console/credits").text


def test_claims_concurrent_fixed_total_and_destination():
    client, result, settings = _account(activated=False)
    other = STORE.create_workspace(result.user.id, "Other")
    other_initial_credit = live_credit_summary(other.id)["total_credits"]
    token, _ = STORE.create_auth_session(user_id=result.user.id, provider="google", label="other",
                                         workspace_id=other.id, ttl_seconds=3600)
    client.cookies.set("tr_session", token)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda a: claim(result.user.id, a, settings),
                      [action for action, _, _ in ACTIONS] * 4))
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_180_000
    assert live_credit_summary(other.id)["total_credits"] == other_initial_credit
    assert all(a["claimed"] for a in client.get("/console/social-rewards").json()["actions"])


def test_uncertain_commit_is_reconciled_and_retry_does_not_pay_twice(monkeypatch):
    client, result, _ = _account()
    original = InMemoryStore.credit_workspace_once

    def commit_then_disconnect(self, workspace_id, amount_microdollars, event_id, **kwargs):
        original(self, workspace_id, amount_microdollars, event_id, **kwargs)
        raise TimeoutError("lost response after commit")

    with monkeypatch.context() as patcher:
        patcher.setattr(InMemoryStore, "credit_workspace_once", commit_then_disconnect)
        assert _post(client, action="github").status_code == 500
    assert client.get("/console/social-rewards").json()["actions"][0]["claimed"] is True
    assert _post(client, action="github").status_code == 200
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_060_000


@pytest.mark.parametrize("body", [
    {"action": "github", "attested": False},
    {"action": "github", "attested": 1},
    {"action": "github", "attested": "true"},
    {"action": "github", "amount": 1_000_000},
    {"action": "github", "workspace_id": "other"},
    {"action": "unknown"},
])
def test_forged_claims_rejected(body):
    client, result, _ = _account()
    # The application maps request-model validation failures to HTTP 400.
    assert _post(client, **body).status_code == 400
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_030_000


@pytest.mark.parametrize("origin", [None, "null", "https://attacker.invalid", "https://testserver", "http://testserver:99"])
def test_claims_are_csrf_protected(origin):
    client, _, _ = _account()
    response = client.post("/console/social-rewards/claim", json={"action": "github"},
                           headers={"Origin": origin} if origin else {})
    assert response.status_code == 403


def test_legacy_and_other_account_cannot_claim():
    client, _, _ = _account(enrolled=False)
    assert client.get("/console/social-rewards").json()["eligible"] is False
    assert _post(client, action="github").status_code == 403


def test_disabled_and_peer_plane_cannot_claim():
    for overrides in [{"social_rewards_enabled": False}, {"social_rewards_plane_id": "aws"}]:
        client, result, _ = _account(_settings(**overrides))
        assert _post(client, action="github").status_code == 409
        assert live_credit_summary(result.workspace.id)["total_credits"] == 1_030_000
        STORE.reset()


def test_shown_is_once_across_sessions_and_dismissal_keeps_claims_available():
    client, _, _ = _account()
    assert _post(client, "shown").json()["show_now"] is True
    assert _post(client, "shown").json()["show_now"] is False
    assert _post(client, "dismiss").json()["dismissed"] is True
    assert _post(client, action="github").status_code == 200


def test_campaign_can_enable_without_youtube():
    assert not campaign_enabled(Settings())
    assert campaign_enabled(_settings(social_rewards_youtube_url=""))


def test_signup_enrollment_preserves_existing_exclusions():
    settings = _settings()
    for provider, email, created_at, expected in [
        ("google", "new@gmail.com", None, 30_000),
        ("github", "oldgithub@gmail.com", "2020-01-01T00:00:00Z", 30_000),
        ("github", "newgithub@gmail.com", "2999-01-01T00:00:00Z", 0),
        ("google", "excluded@hotmail.com", None, 0),
    ]:
        login = _persist_login(OAUTH_PROVIDERS[provider], settings, OAuthUserInfo(
            sub=email, email=email, email_verified=True, provider_account_created_at=created_at,
        ), None)
        assert login.attribution is not None
        assert login.attribution[1] == expected
        assert (STORE.get_social_reward_enrollment(login.user_id) is not None) == (expected > 0)
    returning = _persist_login(OAUTH_PROVIDERS["google"], settings, OAuthUserInfo(
        sub="new@gmail.com", email="new@gmail.com", email_verified=True,
    ), None)
    assert not returning.first_time


@pytest.mark.parametrize("unavailable", ["get_acquisition_attribution", None])
def test_optional_analytics_cannot_block_status_or_committed_receipts(monkeypatch, unavailable):
    from unittest.mock import Mock

    client, result, _ = _account(activated=False)
    activity = Mock(side_effect=TimeoutError("ClickHouse unavailable"))
    monkeypatch.setattr(InMemoryStore, "activity_events", activity)
    if unavailable:
        monkeypatch.setattr(InMemoryStore, unavailable, Mock(side_effect=TimeoutError("optional metadata unavailable")))
    else:
        monkeypatch.setattr(InMemoryStore, "get_acquisition_attribution", lambda self, workspace_id: None)
    assert client.get("/console/social-rewards").status_code == 200
    for _ in range(2):
        response = _post(client, action="github")
        assert response.status_code == 200
        assert response.json()["actions"][0]["claimed"] is True
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_060_000
    activity.assert_not_called()


def test_throttled_successful_calls_do_not_read_reward_storage(monkeypatch):
    from unittest.mock import Mock

    from trusted_router import acquisition

    _, result, _ = _account(activated=False)
    workspace_read = Mock(side_effect=AssertionError("unexpected workspace read"))
    enrollment_read = Mock(side_effect=AssertionError("unexpected enrollment read"))
    monkeypatch.setattr(InMemoryStore, "get_workspace", workspace_read)
    monkeypatch.setattr(InMemoryStore, "get_social_reward_enrollment", enrollment_read)
    monkeypatch.setattr(acquisition, "_usage_check_due", lambda workspace_id: False)
    for _ in range(10):
        acquisition.record_successful_api_call_safely(result.workspace.id, model="test", provider="test")
    workspace_read.assert_not_called()
    enrollment_read.assert_not_called()


def test_delegated_and_disabled_signup_keep_existing_amounts():
    for email, next_target, enabled, expected in [
        ("delegated@gmail.com", "/auth?callback_url=https%3A%2F%2Fexample.com%2Fcallback", True, 0),
        ("disabled@gmail.com", None, False, 30_000),
    ]:
        login = _persist_login(OAUTH_PROVIDERS["google"], _settings(social_rewards_enabled=enabled),
                               OAuthUserInfo(sub=email, email=email, email_verified=True), next_target)
        assert login.attribution[1] == expected
        assert STORE.get_social_reward_enrollment(login.user_id) is None


def test_wrong_account_has_no_access_to_enrollment():
    client, result, _ = _account()
    other = STORE.ensure_user("other@gmail.com")
    token, _ = STORE.create_auth_session(user_id=other.id, provider="google", label="other", ttl_seconds=3600)
    client.cookies.set("tr_session", token)
    assert client.get("/console/social-rewards").json()["eligible"] is False
    assert _post(client, action="github").status_code == 403
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_030_000


def test_existing_authenticated_rate_limit_applies_to_claims(monkeypatch):
    # The window tumbles on the wall-clock minute, so the limiter's clock is
    # pinned: two claims that straddle a minute are in two windows, and the
    # second is then allowed.
    clock = {"now": dt.datetime(2026, 11, 10, 12, 0, 30, tzinfo=dt.UTC)}
    monkeypatch.setattr(storage_rate_limits, "utcnow", lambda: clock["now"])
    client, _, _ = _account(_settings(rate_limit_enabled=True, rate_limit_key_per_window=1))
    # A claim's own body: a redirect to sign in also ends in a 200.
    first = _post(client, action="github")
    assert first.status_code == 200 and first.json()["actions"][0]["claimed"] is True
    clock["now"] = dt.datetime(2026, 11, 10, 12, 0, 59, tzinfo=dt.UTC)
    limited = _post(client, action="github")
    assert limited.status_code == 429
    # The credential's limit of one, not the claim endpoint's own.
    assert limited.headers["x-ratelimit-limit"] == "1"
    # The next window admits a claim again: the pinned clock is the limiter's.
    clock["now"] = dt.datetime(2026, 11, 10, 12, 1, 0, tzinfo=dt.UTC)
    again = _post(client, action="github")
    assert again.status_code == 200 and again.json()["actions"][0]["claimed"] is True


def test_optional_analytics_failure_cannot_fail_a_claim(monkeypatch):
    from trusted_router import acquisition

    client, result, _ = _account()

    def failing_log(*args, **kwargs):
        raise RuntimeError("analytics unavailable")

    monkeypatch.setattr(acquisition, "_log_conversion", failing_log)
    assert _post(client, action="github").status_code == 200
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_060_000


def test_click_is_not_a_claim():
    client, result, _ = _account()
    assert _post(client, "observe", event="social_reward_clicked", placement="api_key_setup",
                 action="github", observation_id="84c35821-8c8f-48ea-8aba-19724a965078").status_code == 200
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_030_000


@pytest.mark.parametrize("url", ["", "javascript:alert(1)", "https://attacker.invalid/@test", "http://youtube.com/@test"])
def test_invalid_destination_hides_and_blocks_only_youtube(url):
    client, result, settings = _account(_settings(social_rewards_youtube_url=url))
    assert campaign_enabled(settings)
    response = client.get("/console/social-rewards").json()
    assert len(response["actions"]) == 4
    assert "youtube" not in {action["id"] for action in response["actions"]}
    assert _post(client, action="youtube").status_code == 422
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_030_000


@pytest.mark.parametrize("change", ["transfer", "delete"])
def test_original_destination_must_still_be_owned_and_active(change):
    client, result, _ = _account()
    if change == "transfer":
        other = STORE.ensure_user("newowner@gmail.com")
        STORE.transfer_workspace_ownership(result.workspace.id, other.id)
    else:
        STORE.update_workspace(result.workspace.id, deleted=True)
    # Keep an accessible workspace so console authentication can resolve.
    STORE.create_workspace(result.user.id, "Remaining")
    assert _post(client, action="github").status_code == 403


def test_observation_requires_auth_origin_and_allowlisted_metadata(monkeypatch):
    from trusted_router.routes.console import social_rewards

    client, result, _ = _account()
    seen = []
    monkeypatch.setattr(social_rewards, 'track_console', lambda *args, **kwargs: seen.append((args, kwargs)))
    body = {'event': 'social_reward_clicked', 'placement': 'api_key_setup', 'action': 'github',
            'observation_id': '84c35821-8c8f-48ea-8aba-19724a965078'}
    assert _post(client, 'observe', **body).status_code == 200
    assert seen[0][0][2] == result.user.id
    assert seen[0][1]['action'] == 'github'
    assert client.post('/console/social-rewards/observe', json=body).status_code == 403
    assert _post(client, 'observe', **{**body, 'action': 'private'}).status_code == 400
    assert _post(client, 'observe', **{**body, 'event': 'social_reward_claimed'}).status_code == 400
    assert _post(client, 'observe', **{**body, 'action': None}).status_code == 422
    client.cookies.clear()
    assert client.post('/console/social-rewards/observe', json=body,
                       headers={'Origin': 'http://testserver'}, follow_redirects=False).status_code == 302


def test_failure_before_commit_leaves_no_receipt_and_retry_grants_once(monkeypatch):
    from trusted_router.social_rewards import claim_event_id

    client, result, _ = _account()

    def unavailable(*args, **kwargs):
        raise TimeoutError('failed before commit')

    with monkeypatch.context() as patcher:
        patcher.setattr(InMemoryStore, 'credit_workspace_once', unavailable)
        assert _post(client, action='github').status_code == 500
    assert not STORE.has_credit_grant(result.workspace.id, claim_event_id(result.user.id, 'github'))
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_030_000
    for _ in range(2):
        assert _post(client, action='github').status_code == 200
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_060_000


def test_status_read_failure_after_commit_does_not_repeat_credit(monkeypatch):
    client, result, _ = _account()

    def unavailable(*args, **kwargs):
        raise TimeoutError('receipt read unavailable')

    with monkeypatch.context() as patcher:
        patcher.setattr(InMemoryStore, 'has_credit_grant', unavailable)
        assert _post(client, action='github').status_code == 500
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_060_000
    assert _post(client, action='github').json()['actions'][0]['claimed']
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_060_000


def test_pause_after_commit_preserves_receipt_and_resume_does_not_repeat():
    from fastapi import HTTPException

    from trusted_router.social_rewards import status

    _, result, settings = _account()
    claim(result.user.id, 'github', settings)
    paused = settings.model_copy(update={'social_rewards_enabled': False})
    with pytest.raises(HTTPException) as error:
        claim(result.user.id, 'github', paused)
    assert error.value.status_code == 409
    progress = status(result.user.id, paused)
    assert not progress['enabled'] and progress['actions'][0]['claimed']
    claim(result.user.id, 'github', settings)
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_060_000


def test_claim_requires_authenticated_session_and_cannot_supply_identity():
    client, result, _ = _account()
    assert _post(client, action='github', user_id=result.user.id).status_code == 400
    client.cookies.clear()
    response = client.post('/console/social-rewards/claim',
                           json={'action': 'github'},
                           headers={'Origin': 'http://testserver'}, follow_redirects=False)
    assert response.status_code == 302
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_030_000


def test_ownership_return_restores_only_original_users_remaining_claims():
    from fastapi import HTTPException

    from trusted_router.social_rewards import status

    _, result, settings = _account(activated=False)
    claim(result.user.id, "github", settings)
    other = STORE.ensure_user("transfer-recipient@gmail.com")
    STORE.transfer_workspace_ownership(result.workspace.id, other.id)
    for user_id in (result.user.id, other.id):
        assert not status(user_id, settings)["eligible"]
        with pytest.raises(HTTPException) as error:
            claim(user_id, "youtube", settings)
        assert error.value.status_code == 403
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_060_000

    STORE.transfer_workspace_ownership(result.workspace.id, result.user.id)
    restored = status(result.user.id, settings)
    assert restored["eligible"]
    assert [a["id"] for a in restored["actions"] if a["claimed"]] == ["github"]
    claim(result.user.id, "github", settings)
    claim(result.user.id, "youtube", settings)
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_090_000
    assert STORE.get_social_reward_enrollment(other.id) is None


def test_pause_signup_cohort_stays_excluded_while_existing_enrollment_resumes():
    from fastapi import HTTPException

    from trusted_router.social_rewards import status

    _, enrolled, settings = _account(activated=False)
    claim(enrolled.user.id, "github", settings)
    STORE.dismiss_social_rewards(enrolled.user.id)
    paused = settings.model_copy(update={"social_rewards_enabled": False})
    with pytest.raises(HTTPException) as error:
        claim(enrolled.user.id, "youtube", paused)
    assert error.value.status_code == 409
    progress = status(enrolled.user.id, paused)
    assert progress["dismissed"] and progress["actions"][0]["claimed"]
    assert live_credit_summary(enrolled.workspace.id)["total_credits"] == 1_060_000

    info = OAuthUserInfo(sub="paused", email="paused@gmail.com", email_verified=True)
    signup = _persist_login(OAUTH_PROVIDERS["google"], paused, info, None)
    assert signup.attribution is not None and signup.attribution[1] == 30_000
    returning = _persist_login(OAUTH_PROVIDERS["google"], settings, info, None)
    assert not returning.first_time and returning.user_id == signup.user_id
    assert STORE.get_social_reward_enrollment(signup.user_id) is None
    with pytest.raises(HTTPException) as error:
        claim(signup.user_id, "github", settings)
    assert error.value.status_code == 403
    assert live_credit_summary(signup.attribution[0])["total_credits"] == 30_000

    claim(enrolled.user.id, "github", settings)
    resumed = claim(enrolled.user.id, "youtube", settings)
    assert resumed["dismissed"]
    assert sum(action["claimed"] for action in resumed["actions"]) == 2
    assert live_credit_summary(enrolled.workspace.id)["total_credits"] == 1_090_000


@pytest.mark.parametrize("change", ["transfer", "delete"])
def test_ownership_transfer_between_eligibility_and_commit_cannot_credit(monkeypatch, change):
    client, result, _ = _account()
    other = STORE.ensure_user('race-owner@gmail.com')
    original = InMemoryStore.credit_workspace_once

    def transfer_then_credit(self, workspace_id, amount_microdollars, event_id, **kwargs):
        if change == "transfer":
            self.transfer_workspace_ownership(workspace_id, other.id)
        else:
            self.update_workspace(workspace_id, deleted=True)
        return original(self, workspace_id, amount_microdollars, event_id, **kwargs)

    monkeypatch.setattr(InMemoryStore, 'credit_workspace_once', transfer_then_credit)
    assert _post(client, action='github').status_code == 403
    assert live_credit_summary(result.workspace.id)['total_credits'] == 1_030_000


def test_four_rewards_now_and_youtube_later_preserve_account_cap():
    client, result, settings = _account(_settings(social_rewards_youtube_url=""))
    for action, _, _ in ACTIONS:
        if action != "youtube":
            assert _post(client, action=action).status_code == 200
            assert _post(client, action=action).status_code == 200
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_150_000
    configured = settings.model_copy(update={
        "social_rewards_youtube_url": "https://www.youtube.com/@trustedrouter",
    })
    progress = claim(result.user.id, "youtube", configured)
    assert len(progress["actions"]) == 5
    claim(result.user.id, "youtube", configured)
    assert live_credit_summary(result.workspace.id)["total_credits"] == 1_180_000


def test_oauth_signup_enrolls_with_youtube_unconfigured():
    login = _persist_login(
        OAUTH_PROVIDERS["google"], _settings(social_rewards_youtube_url=""),
        OAuthUserInfo(sub="four-actions", email="four-actions@gmail.com", email_verified=True),
        None,
    )
    assert login.attribution[1] == 30_000
    assert STORE.get_social_reward_enrollment(login.user_id) is not None


def test_purchase_without_api_use_can_show_but_missing_checkout_context_cannot():
    from trusted_router.rewards_checkout import COOKIE

    client, result, _ = _account(activated=False)
    offer = client.get('/console/social-rewards').json()
    assert offer['purchase_complete'] and 'first_call_complete' not in offer
    client.cookies.delete(COOKIE)
    assert not client.get('/console/social-rewards').json()['purchase_complete']
    assert not _post(client, 'shown').json()['show_now']
    assert not STORE.get_social_reward_enrollment(result.user.id).dismissed


def test_old_payment_and_invalid_checkout_context_cannot_trigger_popup(monkeypatch):
    from trusted_router.rewards_checkout import COOKIE, MAX_AGE, checkout_token

    client, result, _ = _account()
    session = STORE.get_auth_session_by_raw(client.cookies.get('tr_session'))
    # A valid checkout started after the old payment; no new payment has arrived.
    now = int(time.time()) + 10
    monkeypatch.setattr('trusted_router.rewards_checkout.time.time', lambda: now)
    token = checkout_token(session, result.workspace.id, now)
    for invalid in (token, token + 'tampered', 'invalid', '1.' + 'x' * 100,
                    checkout_token(session, result.workspace.id, now - MAX_AGE - 1),
                    checkout_token(session, result.workspace.id, now + 1),
                    checkout_token(session, 'another-workspace', now - 20)):
        client.cookies.set(COOKIE, invalid)
        assert not _post(client, 'shown').json()['show_now']
    assert not STORE.get_social_reward_enrollment(result.user.id).dismissed
