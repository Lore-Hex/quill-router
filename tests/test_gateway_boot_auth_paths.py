"""A boot's signature holds for one path: the enclave sends the retry of an
authorize, a settle or a heartbeat to the same path under /v1, and signs it
again for that one (quill-cloud-proxy
enclave-go/internal/trustedrouter/around_nodes.go)."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.test_gateway_terminal_boot_auth import WORKSPACE, _boot, _header
from tests.test_settle_one_commit import MODEL, _money
from tests.test_settle_one_commit import fixed_catalog as fixed_catalog  # noqa: F401
from tests.test_settle_one_commit import prod_store as prod_store  # noqa: F401
from trusted_router.config import Settings
from trusted_router.main import create_app

GATEWAY = "/internal/gateway/"


@pytest.mark.parametrize("retried", [False, True])
def test_a_boot_signs_each_of_the_three_for_the_path_it_is_sent_to(
    prod_store: tuple[Any, Any, Any], retried: bool,
) -> None:
    store, db, key = prod_store
    db.now = authorized_at = dt.datetime(2026, 12, 24, tzinfo=dt.UTC)
    private, boot = _boot("boot-paths")
    store.observe_gateway_boot(boot)
    client = TestClient(create_app(Settings(
        environment="test", stage_d_eligibility_enabled=True, stage_d_pilot_workspace_ids=WORKSPACE,
        spend_lease_accepted_gcp_image_digests=boot.image_digest,
    ), configure_store_arg=False, init_observability=False))
    sent_to, other = ("/v1", "") if retried else ("", "/v1")

    def send(route: str, body: dict[str, Any], signed_for: str) -> Any:
        raw = json.dumps(body).encode()
        return client.post(f"{sent_to}{GATEWAY}{route}", content=raw, headers={
            "content-type": "application/json",
            "x-tr-boot-auth": _header(private, boot.kid, f"{signed_for}{GATEWAY}{route}", raw),
        })

    def authorize(signed_for: str) -> tuple[dict[str, Any], str | None]:
        answer = send("authorize", {
            "api_key_lookup_hash": key.lookup_hash, "model": MODEL, "estimated_input_tokens": 100,
            "max_output_tokens": 100, "stream": True, "route_type": "chat.completions",
        }, signed_for)
        assert answer.status_code == 200, answer.text
        data = answer.json()["data"]
        return data, store.get_gateway_authorization(data["authorization_id"]).stage_d_boot_kid

    refused, kid = authorize(other)
    assert refused["stage_d"] == {"eligible": False, "reason": "boot_not_accepted"} and kid is None
    authorized, kid = authorize(sent_to)
    assert authorized["stage_d"] == {"eligible": True, "reason": "ok"} and kid == boot.kid

    aid = authorized["authorization_id"]
    heartbeat = {
        "authorization_id": aid, "seq": 1, "started_at_ms": int(authorized_at.timestamp() * 1000),
        "selected_endpoint_id": authorized["endpoint_id"], "elapsed_ms": 1000, "stream": True,
        "usage": {"actual_input_tokens": 14, "actual_output_tokens": 3},
    }
    settle = {
        "authorization_id": aid, "actual_input_tokens": 14, "actual_output_tokens": 7,
        "request_id": "req-paths", "finish_reason": "stop", "status": "success", "streamed": True,
        "elapsed_seconds": 2.0, "selected_model": MODEL, "selected_endpoint": authorized["endpoint_id"],
    }
    for route, body in (("heartbeat", heartbeat), ("settle", settle)):
        row, money = dict(db.gateway_authorizations[aid]), _money(db, WORKSPACE, key.hash)
        answer = send(route, body, other)
        assert answer.status_code in (401, 409) and "boot_not_accepted" in answer.text, (route, answer.text)
        assert db.gateway_authorizations[aid] == row and _money(db, WORKSPACE, key.hash) == money

        answer = send(route, body, sent_to)
        assert answer.status_code == 200, (route, answer.text)
        assert db.gateway_authorizations[aid] != row
    data = answer.json()["data"]
    assert data["settled"] is True and data.get("already_settled") is not True
    assert _money(db, WORKSPACE, key.hash)[0] == data["cost_microdollars"] > 0
