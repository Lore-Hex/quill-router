from dataclasses import replace
from unittest.mock import Mock

import pytest

from trusted_router.config import MorphCustomerApproval
from trusted_router.money import VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS as MINIMUM
from trusted_router.morph_privileged import verified_morph_customer
from trusted_router.provider_contracts import MORPH_KIMI_ABLITERATED_ID as MODEL
from trusted_router.storage import STORE
from trusted_router.storage_models import ApiKey, User, Workspace


def account():
    store = Mock()
    user = User("caller", "employee@Company.example", email_verified=True, phone_verified=True,
                identity_status="approved")
    key = ApiKey("key-id", "", "", "", "", "", "workspace", user.id)
    workspace = Workspace("workspace", "team", "different-owner")
    approval = MorphCustomerApproval(workspace_id=workspace.id, user_id=user.id, domain="company.example")
    store.get_user.return_value = user
    store.user_is_member.return_value = True
    store.get_lifetime_topup_microdollars.return_value = MINIMUM
    return store, user, key, workspace, approval


def test_eligibility_uses_current_key_creator_membership_and_strong_funding():
    store, user, key, workspace, approval = account()
    assert verified_morph_customer(store, key, workspace, approval)
    store.get_user.assert_called_once_with(user.id)
    store.user_is_member.assert_called_once_with(user.id, workspace.id)
    store.get_lifetime_topup_microdollars.assert_called_once_with(user.id, allow_stale=False)
    store.get_lifetime_topup_microdollars.return_value = MINIMUM - 1
    assert not verified_morph_customer(store, key, workspace, approval)
    store.get_lifetime_topup_microdollars.return_value = MINIMUM
    store.user_is_member.return_value = False
    assert not verified_morph_customer(store, key, workspace, approval)


@pytest.mark.parametrize("attrs", [
    {"email_verified": False}, {"phone_verified": False}, {"identity_status": "pending"},
    {"identity_status": "expired"}, {"disabled": True}, {"suspended": True},
    {"account_closed_at": "yesterday"}, {"email": None}, {"email": "a@b@company.example"},
    {"email": "a@sub.company.example"}, {"email": "a@company.example.other"},
    {"email": "a@company.example "}, {"email": "a@c\u043empany.example"}, {"email": "a@gmail.com"},
])
def test_current_account_requirements(attrs):
    store, user, key, workspace, approval = account()
    store.get_user.return_value = replace(user, **attrs)
    assert not verified_morph_customer(store, key, workspace, approval)
    store.get_lifetime_topup_microdollars.assert_not_called()


def test_shared_domain_cannot_be_approved():
    store, user, key, workspace, approval = account()
    store.get_user.return_value = replace(user, email="someone@gmail.com")
    assert not verified_morph_customer(store, key, workspace, approval.model_copy(update={"domain": "gmail.com"}))


@pytest.mark.parametrize("attrs", [
    {"creator_user_id": None}, {"creator_user_id": "different-owner"}, {"workspace_id": "other"},
    {"disabled": True}, {"management": True}, {"scopes": ["inference"]}, {"app_id": "app"},
    {"federated_home": "peer"},
])
def test_no_inherited_workspace_owner_or_delegated_approval(attrs):
    store, _, key, workspace, approval = account()
    assert not verified_morph_customer(store, replace(key, **attrs), workspace, approval)
    assert not verified_morph_customer(store, key, workspace, None)
    assert not verified_morph_customer(store, key, replace(workspace, federated_home="peer"), approval)
    store.get_user.assert_not_called()


def test_gateway_gate_before_hold_and_no_shared_secret_after_eligibility(client, monkeypatch):
    user = STORE.ensure_user("morph-test-user", "user@company.example", email_verified=True)
    ws = STORE.list_workspaces_for_user(user.id)[0]
    _, key = STORE.create_api_key(workspace_id=ws.id, name="test", creator_user_id=user.id)
    _, other_key = STORE.create_api_key(workspace_id=ws.id, name="different-use-case", creator_user_id=user.id)
    path = "/v1/internal/gateway/authorize"
    body = {"api_key_hash": key.hash, "model": MODEL, "idempotency_key": "morph-eligibility-test"}
    assert client.post(path, json=body).status_code == 403
    approval = MorphCustomerApproval(workspace_id=ws.id, user_id=user.id, domain="company.example")
    monkeypatch.setattr(client.app.state.settings, "morph_privileged_approvals", {key.hash: approval})
    assert client.post(path, json=body).status_code == 403
    monkeypatch.setattr(user, "phone_verified", True)
    monkeypatch.setattr(user, "identity_status", "approved")
    STORE.add_lifetime_topup(user.id, MINIMUM, "morph-test-deposit")
    response = client.post(path, json=body)
    assert response.status_code == 503, response.text
    assert "No dedicated Morph route" in response.text
    assert client.post(path, json={**body, "api_key_hash": other_key.hash}).status_code == 403
    assert client.post(path, json={**body, "model": MODEL + ":nitro"}).status_code == 400
    assert client.post(path, json={**body, "model": "trustedrouter/auto", "models": [MODEL]}).status_code == 400
    assert STORE.get_gateway_authorization_by_idempotency_key(ws.id, key.hash, body["idempotency_key"]) is None
