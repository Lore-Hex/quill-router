"""The operator's block on a person, and what a paused workspace's keys may do."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal._shared import internal_service_credential
from trusted_router.storage import STORE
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


def test_an_abuse_pause_stops_management_keys_but_not_the_console(client: TestClient) -> None:
    user = STORE.ensure_user("paused@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw, _ = STORE.create_api_key(
        workspace_id=workspace.id, name="mgmt", creator_user_id=user.id, management=True
    )
    key = {"authorization": f"Bearer {raw}"}
    assert client.get("/v1/keys", headers=key).status_code == 200

    # Any other pause leaves the key alone.
    STORE.update_workspace(workspace.id, billing_paused=True)
    assert client.get("/v1/keys", headers=key).status_code == 200

    assert STORE.record_workspace_abuse_and_demote(
        workspace.id, abuse_ref="case", operator_identity="ops@example.com", reason="abuse"
    )
    refused = client.get("/v1/keys", headers=key)
    assert refused.status_code == 403
    assert "account review" in refused.json()["error"]["message"]
    assert client.get("/v1/keys", headers=_session(user.id)).status_code == 200

    assert STORE.clear_workspace_abuse_pause(
        workspace.id, abuse_ref="clear", operator_identity="ops@example.com", reason="cleared"
    )
    assert client.get("/v1/keys", headers=key).status_code == 200
