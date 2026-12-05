"""Accounts on a disposable email domain must verify identity before use.

The gate is carried on the workspace document as a document-only pause cause,
so gateway authorize and validate refuse without reading the owner; key
creation checks the owner and the creating user directly. Approval lifts it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from scripts import sync_identity_gate
from trusted_router.config import Settings
from trusted_router.errors import assert_workspace_billing_active
from trusted_router.identity_gate import (
    IDENTITY_REQUIRED_MESSAGE,
    IDENTITY_VERIFICATION_PATH,
    identity_paused,
    identity_verification_required,
    require_identity_for_key_creation,
    sync_owner_identity_gate,
)
from trusted_router.main import create_app
from trusted_router.money import VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS
from trusted_router.storage import STORE
from trusted_router.storage_models import (
    IDENTITY_PAUSE_CAUSE,
    CreditProvenance,
    User,
    Workspace,
    document_pause_causes,
    shard_pause_causes,
)

DISPOSABLE = "mail.cx"
VERIFIER = "a" * 48
WEBHOOK_SECRET = "identity-gate-webhook-secret"  # noqa: S105 - test fixture.


# --- unit ---------------------------------------------------------------------


def _user(email: str | None, status: str = "none") -> User:
    return User(id="u1", email=email, identity_status=status)


def test_only_a_disposable_address_without_approved_identity_is_gated() -> None:
    assert identity_verification_required(_user(f"x@{DISPOSABLE}"))
    assert identity_verification_required(_user(f"x@sub.{DISPOSABLE}", "pending"))
    assert identity_verification_required(_user(f"x@{DISPOSABLE}", "declined"))
    assert not identity_verification_required(_user(f"x@{DISPOSABLE}", "approved"))
    assert not identity_verification_required(_user("x@example.com"))
    assert not identity_verification_required(_user(None))
    assert not identity_verification_required(None)


def _gated(*extra: str) -> Workspace:
    return Workspace(
        id="w", name="n", owner_user_id="u", billing_pause_causes=[IDENTITY_PAUSE_CAUSE, *extra]
    )


def _refusal(workspace: Workspace) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        assert_workspace_billing_active(workspace)
    return caught.value


def test_the_gate_answers_a_non_retryable_403_naming_the_verification_page() -> None:
    refusal = _refusal(_gated())
    assert refusal.status_code == 403
    assert not refusal.headers
    error = refusal.detail["error"]  # type: ignore[index]
    assert error["message"] == IDENTITY_REQUIRED_MESSAGE
    assert error["type"] == "verification_required"
    assert error["verification_url"] == IDENTITY_VERIFICATION_PATH == "/console/account/verification"
    assert IDENTITY_VERIFICATION_PATH in error["message"]
    # It outlasts a transient migration quiesce, so it is the answer then too.
    assert _refusal(_gated("migration")).detail["error"]["message"] == IDENTITY_REQUIRED_MESSAGE  # type: ignore[index]
    # An abuse latch keeps its pinned body.
    assert _refusal(_gated("abuse")).detail["error"]["message"] == "billing_paused"  # type: ignore[index]


def test_the_gate_is_owned_by_the_document_and_never_reaches_the_shards() -> None:
    assert shard_pause_causes([IDENTITY_PAUSE_CAUSE, "abuse"]) == ["abuse"]
    assert document_pause_causes(["abuse"], [IDENTITY_PAUSE_CAUSE]) == ["abuse", IDENTITY_PAUSE_CAUSE]
    assert document_pause_causes([], [IDENTITY_PAUSE_CAUSE]) == [IDENTITY_PAUSE_CAUSE]
    # The shard column is STRING(32).
    assert len(IDENTITY_PAUSE_CAUSE) <= 32


# --- helpers ------------------------------------------------------------------


def _client(**settings: Any) -> TestClient:
    return TestClient(create_app(Settings(environment="test", **settings), init_observability=False))


def _make_disposable(user_id: str, local: str) -> User:
    user = STORE.set_user_email(user_id, f"{local}@{DISPOSABLE}")
    assert user is not None and identity_verification_required(user)
    return user


def _authorize(client: TestClient, key_hash: str) -> Any:
    return client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-haiku-4.5",
            "estimated_input_tokens": 8_000,
            "max_output_tokens": 1_000,
        },
    )


def _validate(client: TestClient, key_hash: str) -> Any:
    return client.post(
        "/v1/internal/gateway/validate", json={"api_key_hash": key_hash, "route_type": "chat"}
    )


def _create_key(client: TestClient, email: str, **extra: Any) -> Any:
    return client.post(
        "/v1/keys", headers={"x-trustedrouter-user": email}, json={"name": "k", **extra}
    )


def _assert_identity_403(response: Any) -> None:
    assert response.status_code == 403, response.text
    assert "retry-after" not in response.headers
    error = response.json()["error"]
    assert error["message"] == IDENTITY_REQUIRED_MESSAGE
    assert error["verification_url"] == IDENTITY_VERIFICATION_PATH


def _veriff_approve(
    client: TestClient, user_id: str, session_id: str, *, start: bool = True
) -> Any:
    if start:
        STORE.set_user_identity_status(
            user_id, status="pending", session_id=session_id,
            session_url="https://verify.example/s", increment_attempts=True,
        )
    raw = json.dumps(
        {"verification": {
            "id": session_id, "status": "approved", "code": 9001, "vendorData": user_id,
            "person": {"firstName": "Ada", "lastName": "Lovelace"},
        }},
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return client.post(
        "/v1/internal/veriff/webhook", content=raw,
        headers={"content-type": "application/json", "x-hmac-signature": signature},
    )


def _veriff_client() -> TestClient:
    return _client(
        veriff_enabled=True, veriff_api_key="api-key", veriff_shared_secret_key=WEBHOOK_SECRET,
    )


# --- gateway authorize and validate -----------------------------------------


def test_gateway_refuses_a_gated_owner_and_approval_lifts_it_without_an_operator() -> None:
    client = _veriff_client()
    created = _create_key(client, "gate-authz@example.com")
    assert created.status_code == 201, created.text
    key_hash = created.json()["data"]["hash"]
    workspace_id = STORE.get_key_by_hash(key_hash).workspace_id
    owner_id = STORE.get_workspace(workspace_id).owner_user_id
    assert _authorize(client, key_hash).status_code == 200

    _make_disposable(owner_id, "gate-authz")
    # The hot path reads no user: until the gate is synced, a key that already
    # existed keeps working. That is what the operator sync script is for.
    assert _authorize(client, key_hash).status_code == 200
    assert sync_owner_identity_gate(STORE, owner_id) == [workspace_id]
    assert identity_paused(STORE.get_workspace(workspace_id))

    _assert_identity_403(_authorize(client, key_hash))
    _assert_identity_403(_validate(client, key_hash))
    _assert_identity_403(_create_key(client, f"gate-authz@{DISPOSABLE}"))

    approved = _veriff_approve(client, owner_id, "gate-authz-session")
    assert approved.status_code == 200, approved.text

    assert not identity_paused(STORE.get_workspace(workspace_id))
    assert _authorize(client, key_hash).status_code == 200
    assert _validate(client, key_hash).status_code == 200
    assert _create_key(client, f"gate-authz@{DISPOSABLE}").status_code == 201


def test_an_approved_disposable_owner_and_a_permanent_owner_are_not_gated() -> None:
    client = _client()
    for email in ("gate-permanent@example.com", "gate-approved@example.com"):
        created = _create_key(client, email)
        key_hash = created.json()["data"]["hash"]
        owner_id = STORE.get_workspace(STORE.get_key_by_hash(key_hash).workspace_id).owner_user_id
        if email == "gate-approved@example.com":
            _make_disposable(owner_id, "gate-approved")
            STORE.set_user_identity_status(owner_id, status="approved", verified_name="Ada")
        assert sync_owner_identity_gate(STORE, owner_id) == []
        assert _authorize(client, key_hash).status_code == 200
        assert _validate(client, key_hash).status_code == 200
        assert _create_key(client, STORE.get_user(owner_id).email).status_code == 201


def test_a_replayed_webhook_repairs_a_gate_a_failed_sync_left_behind() -> None:
    client = _veriff_client()
    created = _create_key(client, "gate-replay@example.com")
    key_hash = created.json()["data"]["hash"]
    owner_id = STORE.get_workspace(STORE.get_key_by_hash(key_hash).workspace_id).owner_user_id
    _make_disposable(owner_id, "gate-replay")
    sync_owner_identity_gate(STORE, owner_id)
    assert _veriff_approve(client, owner_id, "gate-replay-session").status_code == 200
    # The approval committed but the gate came back (a sync that never ran).
    workspace_id = STORE.get_key_by_hash(key_hash).workspace_id
    STORE.update_workspace(workspace_id, identity_paused=True)
    _assert_identity_403(_authorize(client, key_hash))

    # Veriff redelivers the same decision: the store answers "replayed", and
    # the webhook syncs anyway.
    replay = _veriff_approve(client, owner_id, "gate-replay-session", start=False)
    assert replay.json()["data"] == {"replayed": True}
    assert replay.status_code == 200, replay.text
    assert _authorize(client, key_hash).status_code == 200


# --- key creation -------------------------------------------------------------


def test_key_creation_refuses_a_gated_owner_and_writes_the_gate() -> None:
    client = _client()
    first = _create_key(client, "gate-keys@example.com")
    workspace_id = STORE.get_key_by_hash(first.json()["data"]["hash"]).workspace_id
    owner_id = STORE.get_workspace(workspace_id).owner_user_id
    _make_disposable(owner_id, "gate-keys")
    assert not identity_paused(STORE.get_workspace(workspace_id))

    _assert_identity_403(_create_key(client, f"gate-keys@{DISPOSABLE}"))
    # The refusal also wrote the gate, so the first key stops too.
    assert identity_paused(STORE.get_workspace(workspace_id))
    _assert_identity_403(_authorize(client, first.json()["data"]["hash"]))


def test_key_creation_by_an_api_key_principal_checks_the_key_creator() -> None:
    client = _client()
    management = _create_key(client, "gate-mgmt@example.com", management=True)
    assert management.status_code == 201, management.text
    raw = management.json()["key"]
    owner_id = STORE.get_key_by_raw(raw).creator_user_id
    _make_disposable(owner_id, "gate-mgmt")

    refused = client.post("/v1/keys", headers={"authorization": f"Bearer {raw}"}, json={"name": "child"})
    _assert_identity_403(refused)


def test_a_gated_member_cannot_mint_a_key_in_a_permanent_owners_workspace() -> None:
    owner = STORE.ensure_user("gate-owner@example.com")
    workspace = STORE.list_workspaces_for_user(owner.id)[0]
    member = _make_disposable(STORE.ensure_user("gate-member@example.com").id, "gate-member")

    with pytest.raises(HTTPException) as caught:
        require_identity_for_key_creation(STORE, workspace, acting_user=member)
    assert caught.value.status_code == 403
    # The owner is fine, so the workspace itself is not gated.
    assert not identity_paused(STORE.get_workspace(workspace.id))
    assert require_identity_for_key_creation(STORE, workspace, acting_user=owner) is workspace


def _session_client(email: str, **settings: Any) -> tuple[TestClient, User, Workspace]:
    client = _client(**settings)
    user = STORE.ensure_user(email)
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_session, _session = STORE.create_auth_session(
        user_id=user.id, provider="test", label="identity gate", ttl_seconds=3600,
        workspace_id=workspace.id, state="active",
    )
    client.cookies.set("tr_session", raw_session)
    client.headers.update({"origin": "http://testserver"})
    return client, user, workspace


def test_chat_browser_key_issuance_refuses_a_gated_user() -> None:
    client, user, _workspace = _session_client("gate-chat@example.com")
    _make_disposable(user.id, "gate-chat")
    _assert_identity_403(client.post("/internal/chat/issue-browser-key"))


def _pkce(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def test_oauth_code_exchange_refuses_a_gated_user() -> None:
    client = _client()
    user = STORE.ensure_user("gate-oauth@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _make_disposable(user.id, "gate-oauth")
    code, _ = STORE.create_oauth_authorization_code(
        workspace_id=workspace.id, user_id=user.id, callback_url="https://app.example/cb",
        key_label="App", ttl_seconds=300, app_id=0,
        code_challenge=_pkce(VERIFIER), code_challenge_method="S256",
    )
    _assert_identity_403(client.post("/v1/auth/keys", json={"code": code, "code_verifier": VERIFIER}))
    assert STORE.list_keys(workspace.id) == []


# --- the console path that unlocks them ---------------------------------------


def test_a_gated_user_signs_in_reaches_verification_and_approval_unlocks_keys() -> None:
    client, user, workspace = _session_client("gate-console@example.com")
    _make_disposable(user.id, "gate-console")

    refused = client.post("/console/api-keys", data={"name": "k"}, follow_redirects=False)
    assert refused.status_code == 303
    assert refused.headers["location"] == "/console/api-keys?error=identity-required"
    flash = client.get(refused.headers["location"])
    assert flash.status_code == 200
    assert "/console/account/verification" in flash.text
    assert STORE.list_keys(workspace.id) == []

    page = client.get("/console/account/verification")
    assert page.status_code == 200
    assert "data-identity-gate" in page.text
    assert identity_paused(STORE.get_workspace(workspace.id))

    # Identity verification itself is not behind the gate (development flow).
    assert STORE.credit_workspace_typed_direct(
        workspace.id, VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS, f"gate-console-fund:{user.id}",
        provenance=CreditProvenance.system_grant(), lifetime_topup_user_id=user.id,
    )
    started = client.post("/console/account/verification/identity/start", follow_redirects=False)
    assert started.status_code == 303
    assert started.headers["location"] == "/console/account/verification?dev=1"

    assert not identity_paused(STORE.get_workspace(workspace.id))
    assert "data-identity-gate" not in client.get("/console/account/verification").text
    created = client.post("/console/api-keys", data={"name": "k"}, follow_redirects=False)
    assert created.status_code == 200, created.text
    assert len(STORE.list_keys(workspace.id)) == 1


# --- operator sync script -----------------------------------------------------


def test_sync_script_dry_runs_then_applies_and_lifts(capsys: pytest.CaptureFixture[str]) -> None:
    user = STORE.ensure_user("gate-script@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _make_disposable(user.id, "gate-script")

    assert sync_identity_gate.main(["--user-id", user.id], store=STORE) == 0
    assert '"would_apply"' in capsys.readouterr().out
    assert not identity_paused(STORE.get_workspace(workspace.id))

    assert sync_identity_gate.main(["--email", f"gate-script@{DISPOSABLE}", "--apply"], store=STORE) == 0
    assert '"applied"' in capsys.readouterr().out
    assert identity_paused(STORE.get_workspace(workspace.id))

    STORE.set_user_identity_status(user.id, status="approved", verified_name="Ada")
    assert sync_identity_gate.main(["--user-id", user.id, "--apply"], store=STORE) == 0
    assert '"lifted"' in capsys.readouterr().out
    assert not identity_paused(STORE.get_workspace(workspace.id))

    assert sync_identity_gate.main(["--user-id", "missing-user"], store=STORE) == 0
    assert '"no_such_user"' in capsys.readouterr().out


def test_sync_skips_workspaces_the_user_only_belongs_to() -> None:
    owner = STORE.ensure_user("gate-shared-owner@example.com")
    workspace = STORE.list_workspaces_for_user(owner.id)[0]
    member = STORE.ensure_user("gate-shared-member@example.com")
    STORE.add_members(workspace.id, [member.email], role="member")
    _make_disposable(member.id, "gate-shared-member")

    changed = sync_owner_identity_gate(STORE, member.id)

    assert workspace.id not in changed
    assert not identity_paused(STORE.get_workspace(workspace.id))


def test_reconciled_veriff_approval_lifts_the_gate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import reconcile_veriff_decisions

    user = STORE.ensure_user("gate-reconcile@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _make_disposable(user.id, "gate-reconcile")
    STORE.set_user_identity_status(
        user.id, status="pending", session_id="gate-reconcile-session",
        session_url="https://verify.example/s", increment_attempts=True,
    )
    sync_owner_identity_gate(STORE, user.id)
    assert identity_paused(STORE.get_workspace(workspace.id))
    monkeypatch.setattr(
        reconcile_veriff_decisions,
        "fetch_veriff_decision",
        lambda _session_id, settings: {"verification": {"status": "approved", "code": 9001}},
    )

    assert reconcile_veriff_decisions.main(["--user-id", user.id, "--apply"], store=STORE) == 0

    assert workspace.id in capsys.readouterr().out
    assert not identity_paused(STORE.get_workspace(workspace.id))
