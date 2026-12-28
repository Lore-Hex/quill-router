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

Each catalog removal is scoped to ``monkeypatch.context()``: the shared
``monkeypatch.undo()`` would also drop conftest's inline executor and leave
real post-commit workers running into later tests.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.pinned_manifests import serve_manifest_rows
from trusted_router import catalog, catalog_ingest, catalog_registry
from trusted_router.provider_manifest_policy import EXPIRED_PROVIDER_MANIFEST
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.storage import STORE

MODEL = "z-ai/glm-5.3-flash"
PRIMARY = "mistralai/mistral-small-2603"
UNRELATED = "deepseek/deepseek-v4-flash"
# A model id may carry an "@"; the endpoint's separator is the last one.
AT_MODEL = "vendor/model@2026-11"
AT_ENDPOINT = f"{AT_MODEL}@some-host/prepaid"


def _authorize(
    client: TestClient, raw_key: str, idempotency_key: str, *, model: str = MODEL,
    models: list[str] | None = None, provider: str | None = None,
) -> dict[str, Any]:
    key = STORE.get_key_by_raw(raw_key)
    assert key is not None
    response = client.post(
        "/internal/gateway/authorize",
        json={
            "api_key_lookup_hash": key.lookup_hash,
            "model": model,
            **({"models": models} if models else {}),
            **({"provider": {"only": [provider], "allow_fallbacks": False}} if provider else {}),
            "estimated_input_tokens": 1_000,
            "max_output_tokens": 200,
            "idempotency_key": idempotency_key,
        },
    )
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def _body(
    authorization_id: str, *, endpoint_id: str | None, model_id: str | None, path: str = "settle",
    streamed: bool = True,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "authorization_id": authorization_id,
        "actual_input_tokens": 26_904,
        "actual_output_tokens": 64,
        "request_id": f"req-{authorization_id}",
        "status": "success" if path == "settle" else "error",
        "elapsed_seconds": 2.4,
        "route_type": "chat.completions",
        "streamed": streamed,
    }
    if endpoint_id is not None:
        body["selected_endpoint"] = endpoint_id
    if model_id is not None:
        body["selected_model"] = model_id
    return body


def _terminal(
    client: TestClient,
    authorization: dict[str, Any],
    *,
    endpoint_id: str | None,
    model_id: str | None = None,
    path: str = "settle",
    prefix: str = "",
    streamed: bool = True,
) -> Any:
    if endpoint_id is not None and model_id is None:
        model_id = MODEL
    body = _body(
        authorization["authorization_id"], endpoint_id=endpoint_id, model_id=model_id, path=path, streamed=streamed,
    )
    return client.post(f"{prefix}/internal/gateway/{path}", json=body)


@contextmanager
def _without(
    monkeypatch: pytest.MonkeyPatch, *, endpoint_ids: tuple[str, ...] = (), model_id: str | None = None
) -> Iterator[None]:
    """This revision's catalog without those endpoints (or every endpoint of
    that model), for the duration of the block only."""
    with monkeypatch.context() as patch:
        doomed = set(endpoint_ids)
        if model_id is not None:
            doomed |= {eid for eid, endpoint in catalog.MODEL_ENDPOINTS.items() if endpoint.model_id == model_id}
        for endpoint_id in doomed:
            patch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
        yield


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


def _billing_state(raw_key: str, authorization: dict[str, Any]) -> tuple[Any, ...]:
    """Everything a terminal can move: the workspace's credit book, the key's
    usage and holds, the authorization row, the generations and the provider
    benchmark samples a refund records."""
    key = STORE.get_key_by_raw(raw_key)
    assert key is not None
    stored = STORE.get_gateway_authorization(authorization["authorization_id"])
    assert stored is not None
    money = STORE.credit_money.get(key.workspace_id)
    return (
        dataclasses.asdict(money) if money is not None else None,
        dataclasses.asdict(key),
        dataclasses.asdict(stored),
        sorted(STORE.generation_store.generations),
        len(STORE.generation_store.provider_benchmarks),
    )


def _unsettled(authorization: dict[str, Any]) -> bool:
    stored = STORE.get_gateway_authorization(authorization["authorization_id"])
    assert stored is not None
    return not stored.settled


# The route that crossed revisions in the Dec 18 refund canary, pinned
# independently of whether today's upstream catalog lists it again.
LYCEUM_MODEL = "qwen/qwen3.8-2.4t-a95b"
LYCEUM_ENDPOINT = f"{LYCEUM_MODEL}@lyceum/prepaid"
LYCEUM_ROW = {
    "id": LYCEUM_MODEL, "upstream_id": LYCEUM_MODEL, "model_type": "chat",
    "endpoints": ["chat/completions"], "context_length": 262144,
    "input_token_price_per_m": 2500000, "output_token_price_per_m": 6000000,
    "cached_input_token_price_per_m": 630000, "routable": True,
}


def _delist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **changes: Any) -> None:
    row = {
        **LYCEUM_ROW, "routable": False, "routable_reason": "delisted-upstream",
        "missing_since": "2026-12-18", **changes,
    }
    manifest = tmp_path / "served_provider_models" / "lyceum.json"
    raw = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**raw, "models": [row]}))
    archive: dict[str, Any] = {}
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", manifest.parent)
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints(delisted=archive)
    assert not models and not endpoints
    monkeypatch.setattr(catalog_registry, "DELISTED_CHAT_SETTLEMENT_ROUTES", archive)
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, LYCEUM_ENDPOINT)
    assert catalog.endpoint_for_id(LYCEUM_ENDPOINT) is None


@pytest.mark.parametrize("path", ["refund", "settle"])
@pytest.mark.parametrize("last_host", [False, True])
def test_delisted_chat_route_finishes_only_prior_holds_at_the_original_price(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, path: str, last_host: bool,
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    original = catalog.MODEL_ENDPOINTS[LYCEUM_ENDPOINT]
    control = _authorize(client, inference_key, "before", model=LYCEUM_MODEL, provider="lyceum")
    args = {"endpoint_id": LYCEUM_ENDPOINT, "model_id": LYCEUM_MODEL, "path": path}
    baseline = _terminal(client, control, **args)
    assert baseline.status_code == 200, baseline.text
    expected = baseline.json()["data"]
    if path == "refund":
        assert expected["cost_microdollars"] == 0
    else:
        assert expected["cost_microdollars"] > 0

    unrelated = _authorize(client, inference_key, "other", model=PRIMARY)
    key = STORE.get_key_by_raw(inference_key)
    assert key is not None
    money = STORE.credit_money[key.workspace_id]
    held, used = money.reserved_microdollars, money.total_usage_microdollars
    prior = _authorize(client, inference_key, "crossing", model=LYCEUM_MODEL, provider="lyceum")
    assert money.reserved_microdollars > held
    _delist(monkeypatch, tmp_path)
    if last_host:
        monkeypatch.delitem(catalog.MODELS, LYCEUM_MODEL)
    assert gateway._endpoint_for_id_compat(LYCEUM_ENDPOINT) == dataclasses.replace(
        original, catalog_valid_until=EXPIRED_PROVIDER_MANIFEST,
    )
    assert not any(e.id == LYCEUM_ENDPOINT for e in catalog.endpoints_for_model(LYCEUM_MODEL))
    untouched = _billing_state(inference_key, unrelated)
    refused = client.post("/internal/gateway/authorize", json={
        "api_key_lookup_hash": key.lookup_hash, "idempotency_key": "after",
        "estimated_input_tokens": 1000, "max_output_tokens": 200, "model": LYCEUM_MODEL,
        "provider": {"only": ["lyceum"], "allow_fallbacks": False},
    })
    assert refused.status_code in {400, 404, 503}, refused.text
    assert _terminal(client, unrelated, **args).status_code == 400
    assert _billing_state(inference_key, unrelated) == untouched

    result = _terminal(client, prior, **args)
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["disposition"] == "finalized"
    for field in ("finalization_outcome", "endpoint_id", "cost_microdollars"):
        assert data[field] == expected[field]
    assert not _unsettled(prior)
    assert money.reserved_microdollars == held
    assert money.total_usage_microdollars == used + expected["cost_microdollars"]
    finalized = _billing_state(inference_key, prior)
    replay = _terminal(client, prior, **args)
    assert replay.status_code == 200 and replay.json()["data"]["already_settled"]
    assert _billing_state(inference_key, prior) == finalized


@pytest.mark.parametrize("changes", [
    {"missing_since": None}, {"missing_since": "not-a-date"}, {"routable_reason": "awaiting-price"},
    {"routable_reason": "operator-hold"}, {"input_token_price_per_m": None},
    {"cached_input_token_price_per_m": -1}, {"price_tiers": []}, {"endpoints": ["images"]},
])
def test_incomplete_or_unrelated_dark_rows_do_not_supply_settlement_prices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changes: dict[str, Any],
) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "lyceum", [LYCEUM_ROW])
    _delist(monkeypatch, tmp_path, **changes)
    assert not catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES
    assert gateway._endpoint_for_id_compat(LYCEUM_ENDPOINT) is None


@pytest.mark.parametrize("prefix", ["", "/v1"])
@pytest.mark.parametrize("names_endpoint", [True, False])
def test_a_settle_on_a_revision_without_the_endpoint_is_retried_and_then_charges_the_same(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    names_endpoint: bool,
    prefix: str,
) -> None:
    control = _authorize(client, inference_key, "skew-control")
    endpoint_id = control["endpoint_id"]
    selected = endpoint_id if names_endpoint else None
    undisturbed = _terminal(client, control, endpoint_id=selected, prefix=prefix)
    assert undisturbed.status_code == 200, undisturbed.text

    skewed = _authorize(client, inference_key, "skew-retried")
    assert skewed["endpoint_id"] == endpoint_id
    before = _billing_state(inference_key, skewed)
    with _without(monkeypatch, endpoint_ids=(endpoint_id,)), caplog.at_level(logging.WARNING):
        refused_here = _terminal(client, skewed, endpoint_id=selected, prefix=prefix)
    assert refused_here.status_code == 503, refused_here.text
    assert _billing_state(inference_key, skewed) == before
    assert refused_here.headers["retry-after"] == "1"
    assert _unsettled(skewed)
    assert any(
        "billing.settle_endpoint_not_in_this_catalog" in record.getMessage()
        and endpoint_id in record.getMessage()
        for record in caplog.records
    )
    assert len(_marked(caplog)) == 1

    retried = _terminal(client, skewed, endpoint_id=selected, prefix=prefix)
    assert retried.status_code == 200, retried.text
    data = retried.json()["data"]
    # A fresh finalize, not a replay of something the 503 wrote.
    assert data["disposition"] == "finalized"
    assert data["finalization_outcome"] == "settled"
    assert data["endpoint_id"] == endpoint_id
    assert data["cost_microdollars"] == undisturbed.json()["data"]["cost_microdollars"] > 0
    assert not _unsettled(skewed)
    # The snapshot sees a terminal's writes, so its equality above means something.
    assert _billing_state(inference_key, skewed) != before


@pytest.mark.parametrize("prefix", ["", "/v1"])
def test_a_refund_on_a_revision_without_the_endpoint_is_retried_too(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    prefix: str,
) -> None:
    authorization = _authorize(client, inference_key, "skew-refund")
    endpoint_id = authorization["endpoint_id"]
    before = _billing_state(inference_key, authorization)
    with _without(monkeypatch, endpoint_ids=(endpoint_id,)), caplog.at_level(logging.WARNING):
        refused_here = _terminal(client, authorization, endpoint_id=endpoint_id, path="refund", prefix=prefix)
    assert refused_here.status_code == 503, refused_here.text
    assert refused_here.headers["retry-after"] == "1"
    assert len(_marked(caplog)) == 1
    # Nothing moved: no hold released, no usage, no row, no sample.
    assert _billing_state(inference_key, authorization) == before

    refunded = _terminal(client, authorization, endpoint_id=endpoint_id, path="refund", prefix=prefix)
    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["data"]["cost_microdollars"] == 0
    assert not _unsettled(authorization)
    assert _billing_state(inference_key, authorization) != before


@pytest.mark.parametrize("path", ["settle", "refund"])
def test_a_fallback_model_named_alone_is_retried_when_its_endpoints_are_missing(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
) -> None:
    """The settle names only the fallback model; the selector finds it
    through the authorization's candidates. With none of that model's
    endpoints in this catalog it is still authorized, so it is retried."""
    control = _authorize(client, inference_key, f"fallback-control-{path}", model=PRIMARY, models=[MODEL])
    undisturbed = _terminal(client, control, endpoint_id=None, model_id=MODEL, path=path)
    assert undisturbed.status_code == 200, undisturbed.text

    skewed = _authorize(client, inference_key, f"fallback-retried-{path}", model=PRIMARY, models=[MODEL])
    before = _billing_state(inference_key, skewed)
    with _without(monkeypatch, model_id=MODEL), caplog.at_level(logging.WARNING):
        refused_here = _terminal(client, skewed, endpoint_id=None, model_id=MODEL, path=path)
    assert refused_here.status_code == 503, refused_here.text
    assert len(_marked(caplog)) == 1
    assert _billing_state(inference_key, skewed) == before

    retried = _terminal(client, skewed, endpoint_id=None, model_id=MODEL, path=path)
    assert retried.status_code == 200, retried.text
    assert retried.json()["data"]["cost_microdollars"] == undisturbed.json()["data"]["cost_microdollars"]
    assert retried.json()["data"].get("model") == undisturbed.json()["data"].get("model")
    assert not _unsettled(skewed)


@pytest.mark.parametrize("listed_here", [True, False])
def test_an_endpoint_the_authorization_does_not_name_is_still_refused(
    client: TestClient,
    inference_key: str,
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
    before = _billing_state(inference_key, authorization)
    with caplog.at_level(logging.WARNING):
        refused = _terminal(client, authorization, endpoint_id=other)
    assert refused.status_code == 400, refused.text
    assert _billing_state(inference_key, authorization) == before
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


def test_a_model_the_authorization_does_not_name_is_still_refused(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    authorization = _authorize(client, inference_key, "skew-unrelated", model=PRIMARY, models=[MODEL])
    with _without(monkeypatch, model_id=UNRELATED), caplog.at_level(logging.WARNING):
        refused = _terminal(client, authorization, endpoint_id=None, model_id=UNRELATED)
    assert refused.status_code == 400, refused.text
    assert not _marked(caplog)
    assert _unsettled(authorization)


def test_the_retry_decision_is_exactly_the_selectors_authorization(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Differential, over authorization shapes, selections and catalog
    removals: whenever the selector finds nothing here, the helper flags a
    retry exactly when the selector resolves the same selection with the full
    catalog (it was authorized), and never otherwise (a 400)."""
    issued = _authorize(client, inference_key, "skew-grid", model=PRIMARY, models=[MODEL])
    stored = STORE.get_gateway_authorization(issued["authorization_id"])
    assert stored is not None
    assert stored.candidate_model_ids and len(stored.candidate_model_ids) == len(stored.candidate_endpoint_ids)
    assert MODEL in stored.candidate_model_ids
    shapes = [
        stored,
        dataclasses.replace(stored, endpoint_id=None),
        dataclasses.replace(stored, candidate_model_ids=[]),
        dataclasses.replace(stored, candidate_endpoint_ids=[], candidate_model_ids=[]),
        dataclasses.replace(stored, endpoint_id=None, candidate_endpoint_ids=[], candidate_model_ids=[]),
        # A candidate whose model id carries an "@", with and without the
        # parallel model list.
        dataclasses.replace(
            stored,
            candidate_endpoint_ids=[*stored.candidate_endpoint_ids, AT_ENDPOINT],
            candidate_model_ids=[*stored.candidate_model_ids, AT_MODEL],
        ),
        dataclasses.replace(
            stored, candidate_endpoint_ids=[*stored.candidate_endpoint_ids, AT_ENDPOINT], candidate_model_ids=[]
        ),
    ]
    unlisted = next(
        endpoint.id
        for endpoint in catalog.MODEL_ENDPOINTS.values()
        if endpoint.model_id == MODEL and endpoint.id not in stored.candidate_endpoint_ids
    )
    endpoint_choices: list[str | None] = [None, *stored.candidate_endpoint_ids, unlisted, AT_ENDPOINT]
    model_choices: list[str | None] = [None, PRIMARY, MODEL, UNRELATED, AT_MODEL, "vendor/model"]
    removals: list[dict[str, Any]] = [
        {"model_id": PRIMARY},
        {"model_id": MODEL},
        {"endpoint_ids": tuple(stored.candidate_endpoint_ids)},
        {"endpoint_ids": (AT_ENDPOINT,)},
    ]
    template = catalog.MODEL_ENDPOINTS[stored.candidate_endpoint_ids[-1]]
    flagged = refused = 0
    with monkeypatch.context() as patch:
        # The full catalog lists the "@" model's endpoint; a removal takes it out.
        patch.setitem(
            catalog.MODEL_ENDPOINTS, AT_ENDPOINT, dataclasses.replace(template, id=AT_ENDPOINT, model_id=AT_MODEL)
        )
        for shape, endpoint_id, model_id in itertools.product(shapes, endpoint_choices, model_choices):
            body = GatewaySettleRequest.model_validate(
                _body(stored.id, endpoint_id=endpoint_id, model_id=model_id)
            )
            authorized = gateway._select_authorized_endpoint(shape, body) is not None
            for removal in removals:
                with _without(monkeypatch, **removal):
                    if gateway._select_authorized_endpoint(shape, body) is not None:
                        continue
                    missing = gateway._authorized_endpoint_missing_here(shape, body)
                case = (shape.endpoint_id, len(shape.candidate_endpoint_ids), len(shape.candidate_model_ids),
                        endpoint_id, model_id, removal)
                assert (missing is not None) == authorized, case
                flagged += missing is not None
                refused += missing is None
    # The grid reaches both answers, not just one.
    assert flagged and refused
