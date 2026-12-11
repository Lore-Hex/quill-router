"""A terminal that reaches a revision whose catalog lacks the authorized
endpoint is retried, not refused.

The catalog is built when a process starts, from its own release's provider
manifests. During a rollout the authorize can run on a revision whose hourly
manifest admitted a route that the older revision still leaves out (a
provider's row flipped to routable). That older revision used to answer the
settle 400 "selected endpoint was not authorized", which the gateway's outbox
files as dead: the request was served and never charged. The settle must
instead answer a retryable 503 that changes nothing, so the retry reaches a
revision that can price the endpoint and charges exactly what an undisturbed
settle charges. A selection the authorization does not name stays a 400.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from trusted_router import catalog
from trusted_router.storage import STORE

MODEL = "z-ai/glm-5.3-flash"


def _authorize(client: TestClient, raw_key: str, idempotency_key: str) -> dict[str, Any]:
    key = STORE.get_key_by_raw(raw_key)
    assert key is not None
    response = client.post(
        "/internal/gateway/authorize",
        json={
            "api_key_lookup_hash": key.lookup_hash,
            "model": MODEL,
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 200,
            "idempotency_key": idempotency_key,
        },
    )
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def _terminal(
    client: TestClient,
    authorization: dict[str, Any],
    *,
    endpoint_id: str | None,
    path: str = "settle",
) -> Any:
    body: dict[str, Any] = {
        "authorization_id": authorization["authorization_id"],
        "actual_input_tokens": 26_904,
        "actual_output_tokens": 64,
        "request_id": f"req-{authorization['authorization_id']}",
        "status": "success" if path == "settle" else "error",
        "elapsed_seconds": 2.4,
        "route_type": "chat.completions",
        "streamed": True,
    }
    if endpoint_id is not None:
        body["selected_endpoint"] = endpoint_id
        body["selected_model"] = MODEL
    return client.post(f"/internal/gateway/{path}", json=body)


def _marked(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The line "TR Gateway: settle 503 not marked retryable" pairs with each
    settle or refund 503 (its counter matches this logger at WARNING)."""
    return [
        record
        for record in caplog.records
        if record.name == "trusted_router.services.async_settle_handler"
        and record.levelno == logging.WARNING
        and record.getMessage() == "async_settle.unavailable reason=endpoint_not_in_this_catalog"
    ]


def _unsettled(authorization: dict[str, Any]) -> bool:
    stored = STORE.get_gateway_authorization(authorization["authorization_id"])
    assert stored is not None
    return not stored.settled


@pytest.mark.parametrize("names_endpoint", [True, False])
def test_a_settle_on_a_revision_without_the_endpoint_is_retried_and_then_charges_the_same(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    names_endpoint: bool,
) -> None:
    control = _authorize(client, inference_key, "skew-control")
    endpoint_id = control["endpoint_id"]
    undisturbed = _terminal(client, control, endpoint_id=endpoint_id if names_endpoint else None)
    assert undisturbed.status_code == 200, undisturbed.text

    skewed = _authorize(client, inference_key, "skew-retried")
    assert skewed["endpoint_id"] == endpoint_id
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
    with caplog.at_level(logging.WARNING):
        refused_here = _terminal(client, skewed, endpoint_id=endpoint_id if names_endpoint else None)
    assert refused_here.status_code == 503, refused_here.text
    assert refused_here.headers["retry-after"] == "1"
    assert _unsettled(skewed)
    assert any(
        "billing.settle_endpoint_not_in_this_catalog" in record.getMessage()
        and endpoint_id in record.getMessage()
        for record in caplog.records
    )
    assert len(_marked(caplog)) == 1

    monkeypatch.undo()
    retried = _terminal(client, skewed, endpoint_id=endpoint_id if names_endpoint else None)
    assert retried.status_code == 200, retried.text
    data = retried.json()["data"]
    # A fresh finalize, not a replay of something the 503 wrote.
    assert data["disposition"] == "finalized"
    assert data["finalization_outcome"] == "settled"
    assert data["endpoint_id"] == endpoint_id
    assert data["cost_microdollars"] == undisturbed.json()["data"]["cost_microdollars"] > 0
    assert not _unsettled(skewed)


def test_a_refund_on_a_revision_without_the_endpoint_is_retried_too(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    authorization = _authorize(client, inference_key, "skew-refund")
    endpoint_id = authorization["endpoint_id"]
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
    with caplog.at_level(logging.WARNING):
        refused_here = _terminal(client, authorization, endpoint_id=endpoint_id, path="refund")
    assert refused_here.status_code == 503, refused_here.text
    assert refused_here.headers["retry-after"] == "1"
    assert len(_marked(caplog)) == 1
    assert _unsettled(authorization)

    monkeypatch.undo()
    refunded = _terminal(client, authorization, endpoint_id=endpoint_id, path="refund")
    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["data"]["cost_microdollars"] == 0
    assert not _unsettled(authorization)


@pytest.mark.parametrize("listed_here", [True, False])
def test_an_endpoint_the_authorization_does_not_name_is_still_refused(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listed_here: bool,
) -> None:
    authorization = _authorize(client, inference_key, "skew-unauthorized")
    stored = STORE.get_gateway_authorization(authorization["authorization_id"])
    assert stored is not None
    other = next(
        endpoint.id
        for endpoint in catalog.MODEL_ENDPOINTS.values()
        if endpoint.model_id == MODEL and endpoint.id not in stored.candidate_endpoint_ids
    ) if listed_here else f"{MODEL}@nonesuch/prepaid"
    with caplog.at_level(logging.WARNING):
        refused = _terminal(client, authorization, endpoint_id=other)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"] == (
        "selected endpoint was not authorized for this gateway request"
    )
    assert _unsettled(authorization)
    assert any(
        "billing.settle_endpoint_not_authorized" in record.getMessage()
        and other in record.getMessage()
        for record in caplog.records
    )
    # A refusal is not backpressure: no marked line, which would pair with
    # (and hide) a real 503.
    assert not _marked(caplog)
