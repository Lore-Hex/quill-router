"""A leaked bearer can surrender itself without gaining key management access."""

import pytest
from fastapi.testclient import TestClient

from trusted_router.storage import STORE, InMemoryStore

DISABLE = "/v1/keys/self/disable"


@pytest.mark.parametrize("options", [{}, {"management": True}, {"scopes": ["balance:read"]}])
def test_disable_only_the_presented_key(client: TestClient, user_headers, inference_headers, options):
    created = client.post("/v1/keys", headers=user_headers, json={"name": "exposed", **options})
    assert created.status_code == 201
    headers = {"Authorization": f"Bearer {created.json()['key']}"}
    key_hash = created.json()["data"]["hash"]
    if not options.get("management"):
        assert client.get("/v1/keys", headers=headers).status_code == 403

    result = client.post(DISABLE, headers=headers)
    assert result.status_code == 200
    assert result.json() == {"data": {"disabled": True}}
    assert client.get("/v1/key", headers=headers).status_code == 401
    assert client.post(DISABLE, headers=headers).status_code == 401
    assert client.get("/v1/key", headers=inference_headers).status_code == 200
    saved = client.get(f"/v1/keys/{key_hash}", headers=user_headers).json()["data"]
    assert saved["disabled"] is True
    assert saved["name"] == "exposed"


def test_self_disable_stops_gateway_auth(client: TestClient, inference_key, inference_headers):
    key = STORE.get_key_by_raw(inference_key)
    payload = {"api_key_lookup_hash": key.lookup_hash}
    assert client.post("/v1/internal/gateway/validate", json=payload).status_code == 200
    assert client.post(DISABLE, headers=inference_headers).status_code == 200
    assert client.post("/v1/internal/gateway/validate", json=payload).status_code == 401
    assert client.post(
        "/v1/internal/gateway/authorize",
        json={**payload, "model": "anthropic/claude-sonnet-5"},
    ).status_code == 401


def test_disable_rejects_ambiguous_targets(client: TestClient, inference_headers, user_headers):
    other = client.post("/v1/keys", headers=user_headers, json={"name": "other"}).json()
    target = other["data"]["hash"]
    assert client.get(DISABLE, headers=inference_headers).status_code == 405
    assert client.post(DISABLE, headers=inference_headers, params={"hash": target}).status_code == 400
    assert client.post(
        DISABLE, headers=inference_headers, json={"hash": target, "disabled": False},
    ).status_code == 400
    both = [*inference_headers.items(), ("authorization", f"Bearer {other['key']}")]
    assert client.post(DISABLE, headers=both).status_code == 400
    assert client.get("/v1/key", headers=inference_headers).status_code == 200
    assert STORE.get_key_by_hash(target).disabled is False


def test_disable_requires_real_api_key(client: TestClient, inference_key):
    key = STORE.get_key_by_raw(inference_key)
    session, _ = STORE.create_auth_session(
        user_id=key.creator_user_id, provider="google", label="test",
        workspace_id=key.workspace_id, ttl_seconds=3600, state="active",
    )
    assert client.post(DISABLE).status_code == 401
    for value in ("sk-tr-invalid", key.hash):
        assert client.post(DISABLE, headers={"Authorization": f"Bearer {value}"}).status_code == 401
    assert client.post(DISABLE, headers={"Authorization": f"Bearer {session}"}).status_code == 403
    client.cookies.set("tr_session", session)
    assert client.post(DISABLE).status_code == 403
    assert STORE.get_key_by_raw(inference_key).disabled is False


def test_concurrent_removal_does_not_report_success(client, inference_headers, monkeypatch):
    monkeypatch.setattr(InMemoryStore, "update_key", lambda *args: None)
    assert client.post(DISABLE, headers=inference_headers).status_code == 401


def test_disable_docs_and_auth_contract(client: TestClient):
    operation = client.get("/openapi.json").json()["paths"][DISABLE]["post"]
    assert operation["security"] == [{"BearerAuth": []}]
    assert operation["servers"] == [{"url": "https://trustedrouter.com"}]
    assert "requestBody" not in operation
    assert f"https://trustedrouter.com{DISABLE}" in client.get("/docs").text
