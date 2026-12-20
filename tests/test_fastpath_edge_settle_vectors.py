"""Hold fastpath/testdata/edge_settles_v1.json to scripts/fastpath/edge_settle_vectors.py."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from trusted_router.services import async_settle_handler, fastpath_settle

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "fastpath" / "testdata" / "edge_settles_v1.json"


@pytest.fixture(scope="module")
def vectors() -> Any:
    with pytest.MonkeyPatch.context() as path:
        path.syspath_prepend(str(ROOT / "scripts" / "fastpath"))
        return importlib.import_module("edge_settle_vectors")


def test_edge_settle_vectors_match_generator(vectors: Any) -> None:
    assert FIXTURE.read_text(encoding="utf-8") == vectors.render()


def test_edge_settle_vectors_cover_good_and_refused_shapes() -> None:
    data: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    names = [case["name"] for case in data]
    assert len(names) == len(set(names))

    good = [case for case in data if case["expect"]["ask"] is not None]
    refused = [case for case in data if case["expect"]["refusal"] is not None]
    assert len(good) + len(refused) == len(data)
    assert len(good) >= 20
    assert len(refused) >= 90

    routes = {case["settle"]["route_type"] for case in good}
    assert routes == {"chat.completions", "responses", "decide"}
    assert {case["settle"]["streamed"] for case in good} == {True, False}
    assert any(case["settle"]["charge"] == 0 for case in good)
    assert any(case["settle"]["charge"] > 0 for case in good)
    assert any((case["row"]["heartbeat_seq"] or 0) > 0 for case in good)
    assert any(case["row"]["heartbeat_seq"] == 0 for case in good)
    assert any(case["row"]["heartbeat_seq"] is None for case in good)
    assert any("." in case["row"]["created_at"] for case in good)
    assert any("." not in case["row"]["created_at"] for case in good)

    for usage_field in (
        "uncached_input_tokens",
        "total_prompt_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "reasoning_tokens",
    ):
        assert any(case["settle"]["usage"][usage_field] == 0 for case in good), usage_field
        assert any(case["settle"]["usage"][usage_field] > 0 for case in good), usage_field

    for case in good:
        ask = case["expect"]["ask"]
        assert case["expect"]["refusal"] is None
        assert ask["origin"] == "async_v1"
        full_bytes = ask["full"].encode("utf-8")
        assert hashlib.sha256(full_bytes).hexdigest() == ask["full_sha256"]
        wire = json.loads(ask["frontdoor_body"])
        assert wire["Envelope"] == ask["envelope"]
        assert wire["Row"] == ask["row"]
        assert wire["Charge"] == ask["charge"] == case["settle"]["charge"]
        assert base64.b64decode(wire["Full"]) == full_bytes
        assert base64.b64decode(wire["Money"]) == ask["money"].encode("utf-8")
        assert wire["Origin"] == "async_v1"
        won = json.loads(ask["won"])
        assert won["data"]["acceptance"] == {
            "status": "duplicate",
            "payload_hash": case["settle"]["payload_hash"],
            "settlement_status": "settled",
        }
        assert won["data"]["trusted_router_settlement"]["settlement_status"] == "settled"
        assert won["data"]["trusted_router_settlement"]["poll_after_ms"] is None

    reasons = {case["expect"]["refusal"]["reason"] for case in refused}
    assert reasons == {"not_marked", "settled", "not_as_written", "not_the_tickets", "not_let_in"}
    for case in refused:
        assert case["expect"]["ask"] is None
        assert case["expect"]["refusal"]["python_rule"]


def test_oversized_marked_record_is_not_sent_to_front_door(vectors: Any) -> None:
    """A marked row whose full record exceeds FULL_RECORD_MAX_BYTES never calls /v1/settle."""
    # The tag appears in authorization, generation and activity payloads, so
    # 700 KiB puts the encoded version 1 record past the 2 MiB bound.
    huge_auth = vectors._auth(
        "gwa-edge-oversized",
        tags={"blob": "x" * 700_000},
        region="us-central1",
    )
    db_row = vectors._db_row_from_auth(huge_auth)
    snap = vectors._billing_snapshot([vectors.BASE_ENDPOINT])
    cfg = vectors._settings()
    rt = vectors._runtime()
    raw_bytes, _facts = vectors._signed_settle_request(
        ticket_auth=huge_auth,
        snapshot=snap,
        selected_endpoint=vectors.ENDPOINT_ID,
        raw_usage={
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        },
        route_type="chat.completions",
        streamed=True,
        rt=rt,
        cfg=cfg,
    )
    providers = {vectors.PROVIDER_SLUG: vectors._provider(vectors.PROVIDER_SLUG, vectors.PROVIDER_NAME)}
    models = {vectors.MODEL_ID: vectors._model(vectors.MODEL_ID, vectors.PROVIDER_SLUG)}
    endpoints = {vectors.ENDPOINT_ID: vectors.BASE_ENDPOINT}
    assert fastpath_settle.FULL_RECORD_MAX_BYTES == 2 << 20
    with vectors._patched_env(
        db_row, cfg, providers=providers, models=models, endpoints=endpoints
    ) as (sent, _outbox):
        resp = async_settle_handler.handle(
            raw_bytes,
            kind="settle",
            runtime=rt,
            settings=cfg,
            started=0.0,
            synchronous=False,
        )
    assert len(sent) == 0
    assert resp.status_code == 200
    body = json.loads(bytes(resp.body).decode("utf-8"))
    assert body["data"]["acceptance"]["status"] == "sync_required"
