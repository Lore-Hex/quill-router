"""The operator's block on a person: the route, and everywhere it ends access."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from tests.test_oauth_increment_d import APP_ID, CHALLENGE, REDIRECT, VERIFIER
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.oauth_app_policy import oauth_app_can_authorize
from trusted_router.routes.internal._shared import internal_service_credential
from trusted_router.storage import STORE
from trusted_router.storage_models import OAuthApp, User
from trusted_router.storage_user_access import USER_ACCESS_EVENT

_OPERATOR = {
    "authorization": "Bearer operator-secret",
    "x-trustedrouter-operator-identity": "ops@example.com",
}
_BLOCK = {"action": "block", "reason": "confirmed abuse"}


@pytest.fixture
def settings() -> Settings:
    return Settings(
        environment="test",
        operator_token="operator-secret",  # noqa: S106 - test credential.
        operator_identities="ops@example.com",
    )


@pytest.fixture
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings, init_observability=False))


def _session(user_id: str) -> dict[str, str]:
    raw, _ = STORE.create_auth_session(
        user_id=user_id, provider="github", label="test", ttl_seconds=3600
    )
    return {"authorization": f"Bearer {raw}"}


def _url(user_id: str) -> str:
    return f"/internal/admin/users/{user_id}/access"


def test_block_ends_a_signed_in_persons_access_and_restore_returns_it(
    client: TestClient,
) -> None:
    user = STORE.ensure_user("prober@example.com")
    bystander = STORE.ensure_user("bystander@example.com")
    theirs, others = _session(user.id), _session(bystander.id)
    assert client.get("/v1/keys", headers=theirs).status_code == 200

    for applied in (True, False):
        response = client.post(_url(user.id), headers=_OPERATOR, json=_BLOCK)
        assert response.status_code == 200
        assert response.json()["data"] == {
            "user_id": user.id, "action": "block", "applied": applied,
        }
    assert client.get("/v1/keys", headers=theirs).status_code == 401
    # The gap this closes: a pause never stopped them opening another workspace.
    assert client.post(
        "/v1/workspaces", headers=theirs, json={"name": "another"}
    ).status_code == 401
    assert client.get("/v1/keys", headers=others).status_code == 200

    response = client.post(
        f"/v1{_url(user.id)}", headers=_OPERATOR, json={"action": "restore", "reason": "cleared"}
    )
    assert response.status_code == 200 and response.json()["data"]["applied"] is True
    assert client.get("/v1/keys", headers=theirs).status_code == 200

    events = [e for e in STORE.user_access_events.values() if e["user_id"] == user.id]
    assert [(e["action"], e["operator_identity"], e["reason"]) for e in events] == [
        ("block", "ops@example.com", "confirmed abuse"),
        ("restore", "ops@example.com", "cleared"),
    ]


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({**_OPERATOR, "authorization": "Bearer wrong"}, 401),
        ({**_OPERATOR, "x-trustedrouter-operator-identity": "unknown@example.com"}, 403),
    ],
)
def test_block_is_the_operators_alone(
    client: TestClient, headers: dict[str, str], status: int
) -> None:
    user = STORE.ensure_user("target@example.com")
    assert client.post(_url(user.id), headers=headers, json=_BLOCK).status_code == status
    # A signed-in person is no operator, least of all over someone else.
    assert client.post(_url(user.id), headers=_session(user.id), json=_BLOCK).status_code == 401
    stored = STORE.get_user(user.id)
    assert stored is not None and not stored.disabled


@pytest.mark.parametrize(
    "body",
    [
        {"reason": "no action"},
        {"action": "clear", "reason": "unknown action"},
        {"action": ["block"], "reason": "not a string"},
        {"action": "block"},
        {"action": "block", "reason": " "},
    ],
)
def test_block_refuses_an_unclear_request(client: TestClient, body: dict[str, Any]) -> None:
    user = STORE.ensure_user("target@example.com")
    assert client.post(_url(user.id), headers=_OPERATOR, json=body).status_code == 400
    stored = STORE.get_user(user.id)
    assert stored is not None and not stored.disabled


def test_block_names_a_missing_user_and_a_closed_account(client: TestClient) -> None:
    assert client.post(_url("absent"), headers=_OPERATOR, json=_BLOCK).status_code == 404
    user = STORE.ensure_user("closed@example.com")
    STORE.close_user_account(user.id)
    for action in ("block", "restore"):
        response = client.post(
            _url(user.id), headers=_OPERATOR, json={"action": action, "reason": "x"}
        )
        assert response.status_code == 409


@pytest.mark.parametrize("prefix", ["", "/v1"])
def test_only_exact_operator_paths_use_the_operator_token(
    settings: Settings, prefix: str
) -> None:
    operator = ("operator", "operator-secret")
    for path in ("users/u/access", "workspaces/w/abuse", "workspaces/w/trust-override"):
        assert internal_service_credential(settings, f"{prefix}/internal/admin/{path}") == operator
    for path in (
        "users/u/abuse", "workspaces/w/access", "users//access", "users/u/access/extra",
        "users/u", "users/access", "others/u/access", "",
    ):
        assert internal_service_credential(settings, f"{prefix}/internal/admin/{path}")[0] == "gateway"


def test_spanner_block_writes_the_user_and_its_audit_record_together() -> None:
    store, database = make_fake_store()
    user = store.ensure_user("prober@example.com", trial_credit_microdollars=0)
    assert store.set_user_blocked(
        user.id, blocked=True, operator_identity="ops@example.com", reason="confirmed abuse"
    )
    events = [
        json.loads(row.body)
        for (kind, key), row in database.rows.items()
        if kind == USER_ACCESS_EVENT and key.startswith(f"{user.id}#")
    ]
    assert len(events) == 1 and events[0]["action"] == "block"
    stored = store.get_user(user.id)
    assert stored is not None and stored.disabled


def _block(user_id: str, blocked: bool = True) -> None:
    assert STORE.set_user_blocked(
        user_id, blocked=blocked, operator_identity="ops@example.com", reason="confirmed abuse"
    )


def test_block_stops_that_persons_management_keys_alone(client: TestClient) -> None:
    owner = STORE.ensure_user("owner@example.com")
    prober = STORE.ensure_user("prober@example.com")
    workspace = STORE.list_workspaces_for_user(owner.id)[0]

    def key(creator_user_id: str | None) -> dict[str, str]:
        raw, _ = STORE.create_api_key(
            workspace_id=workspace.id,
            name="mgmt",
            creator_user_id=creator_user_id,
            management=True,
        )
        return {"authorization": f"Bearer {raw}"}

    theirs, others, ownerless = key(prober.id), key(owner.id), key(None)
    raw_inference, _ = STORE.create_api_key(
        workspace_id=workspace.id, name="inference", creator_user_id=prober.id
    )
    inference = {"authorization": f"Bearer {raw_inference}"}
    # A key their key makes is theirs as well.
    made = client.post("/v1/keys", headers=theirs, json={"name": "made", "management": True})
    assert made.status_code in {200, 201}, made.text
    made_by_theirs = {"authorization": f"Bearer {made.json()['key']}"}
    # Approving an app by key, which checks the key on a path of its own.
    consent = {
        "callback_url": "https://app.example.com/cb",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    for headers in (theirs, made_by_theirs, others, ownerless):
        assert client.get("/v1/keys", headers=headers).status_code == 200
        assert client.get("/v1/auth", headers=headers, params=consent).status_code == 200

    _block(prober.id)
    for headers in (theirs, made_by_theirs):
        for path in ("/v1/keys", "/v1/oauth/authorized-apps", "/v1/auth/session"):
            assert client.get(path, headers=headers).status_code == 401
        assert client.get("/v1/auth", headers=headers, params=consent).status_code == 401
    for headers in (others, ownerless):
        assert client.get("/v1/keys", headers=headers).status_code == 200
    # Their inference keys are for the workspace's own pause to stop.
    assert client.get("/v1/key", headers=inference).status_code == 200
    # MCP checks keys for itself.
    for headers, refused in (
        (theirs, True), (made_by_theirs, True), (others, False), (ownerless, False), (inference, False)
    ):
        call = {"name": "credits-get", "arguments": {}}
        answer = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        ).text
        assert ("Invalid TrustedRouter API key" in answer) is refused, answer
        assert ("total_credits" in answer) is not refused, answer
    # A teammate can still revoke what the blocked person left behind.
    for stored in STORE.list_keys(workspace.id):
        if stored.creator_user_id == prober.id:
            assert client.delete(f"/v1/keys/{stored.hash}", headers=others).status_code == 200

    _block(prober.id, blocked=False)
    assert client.get("/v1/keys", headers=key(prober.id)).status_code == 200


def test_block_stops_an_app_sign_in_approved_before_it(client: TestClient) -> None:
    developer = STORE.ensure_user("developer@example.com")
    prober = STORE.ensure_user("prober@example.com")
    STORE.create_oauth_app(
        OAuthApp(id=APP_ID, owner_user_id=developer.id, name="App", redirect_uris=[REDIRECT])
    )
    workspace = STORE.list_workspaces_for_user(prober.id)[0]

    def code(client_app_id: str) -> str:
        raw, _ = STORE.create_oauth_authorization_code(
            workspace_id=workspace.id,
            user_id=prober.id,
            callback_url=REDIRECT,
            key_label="App",
            ttl_seconds=600,
            app_id=1,
            code_challenge=CHALLENGE,
            code_challenge_method="S256",
            client_app_id=client_app_id,
            scopes=["inference", "profile"],
        )
        return raw

    def codes() -> tuple[str, str]:
        return code(""), code(APP_ID)

    def exchange(approved: tuple[str, str]) -> tuple[Any, Any]:
        legacy_code, token_code = approved
        return (
            client.post("/v1/auth/keys", json={"code": legacy_code, "code_verifier": VERIFIER}),
            client.post(
                "/v1/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": token_code,
                    "code_verifier": VERIFIER,
                    "client_id": APP_ID,
                    "redirect_uri": REDIRECT,
                },
            ),
        )

    legacy, token = exchange(codes())
    assert (legacy.status_code, token.status_code) == (200, 200), (legacy.text, token.text)
    delegated = {"authorization": f"Bearer {token.json()['access_token']}"}
    assert client.get("/v1/auth/userinfo", headers=delegated).json()["data"]["sub"] == prober.id

    approved = codes()
    keys = len(STORE.list_keys(workspace.id))
    _block(prober.id)
    legacy, token = exchange(approved)
    assert legacy.status_code == 403
    assert token.status_code == 400 and token.json()["error"] == "invalid_grant"
    assert len(STORE.list_keys(workspace.id)) == keys
    assert client.get("/v1/auth/userinfo", headers=delegated).status_code == 401

    # A blocked developer's app takes no sign-ins, whoever is signing in.
    _block(prober.id, blocked=False)
    approved = codes()
    _block(developer.id)
    _, token = exchange(approved)
    assert token.status_code == 400 and token.json()["error"] == "invalid_grant"
    for path, params in (
        ("/v1/auth", {"callback_url": REDIRECT}),
        ("/v1/oauth/authorize", {"redirect_uri": REDIRECT, "response_type": "code"}),
    ):
        page = client.get(
            path,
            params={
                **params,
                "client_id": APP_ID,
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
            },
        )
        assert page.status_code == 400 and "client_id is unknown or suspended" in page.text
    assert client.get("/v1/auth/userinfo", headers=delegated).status_code == 200


def test_only_a_block_stops_an_owners_app() -> None:
    app = OAuthApp(id=APP_ID, owner_user_id="u", name="App", redirect_uris=[REDIRECT])
    owner = User(id="u", email="u@example.com")
    assert oauth_app_can_authorize(app, owner)
    owner.disabled = True
    assert not oauth_app_can_authorize(app, owner)
    owner.account_closed_at = "2026-01-01T00:00:00Z"
    assert oauth_app_can_authorize(app, owner)
