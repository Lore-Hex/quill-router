"""What an async-v1 settle says of its request beside what it used
(docs/design/async-settle-activity.md). The rules of the member itself are the
activity cases of fastpath/testdata/async_settle_bodies_v1.json, and the edge's
rows those of edge_settles_v1.json; here is what the router makes of it."""

from __future__ import annotations

import copy
import dataclasses
import json
from typing import Any

import pytest
from fastapi import HTTPException

from tests.test_async_settle_handler import WIRE, _drain_async, call, env, prepare, row_for
from trusted_router.storage_models import Generation

__all__ = ["env"]

REQUEST_ID = "rlog_0123456789abcdef0123456789abcdef"
CLIENT = {
    "v": 1, "source": "stainless", "sdk": "openai-python", "sdk_version": "1.99.0", "lang": "python",
    "runtime": "cpython/3.12.1", "os": "macos", "arch": "arm64", "timeout_ms": 60_000, "attempt": 2,
    "prev_outcome": "http_error", "prev_error_class": "read_timeout", "prev_host": "apex", "prev_elapsed_ms": 900,
    "since_first_ms": 1_500, "stream": True, "failover_used": False,
}
ACTIVITY: dict[str, Any] = {
    "v": 1, "app": "Example App", "finish_reason": "tool_calls", "elapsed_ms": 1_234, "first_token_ms": 321,
    "user": "user-7", "session_id": "session-7", "http_referer": "https://app.example/chat",
    "app_categories": ["cli-agent", "chat"], "gateway_request_id": REQUEST_ID, "client": CLIENT,
}
# The same request as the gateway's older settle message says it.
OLDER = {
    "app": "Example App", "finish_reason": "tool_calls", "elapsed_seconds": 1.234, "first_token_seconds": 0.321,
    "user": "user-7", "session_id": "session-7", "http_referer": "https://app.example/chat",
    "app_categories": ["cli-agent", "chat"], "gateway_request_id": REQUEST_ID, "client": CLIENT,
}


def _generation(auth: Any, body: dict[str, Any]) -> dict[str, Any]:
    return dataclasses.asdict(Generation.from_settle_body(
        authorization=auth, provider_name="OpenAI", body=body, input_tokens=1, output_tokens=1,
        actual_cost_microdollars=2,
    ))


@pytest.mark.parametrize("synthetic", [False, True])
def test_its_row_is_the_older_wires(env: Any, synthetic: bool) -> None:
    body, auth, _ = prepare(env)
    said = {**ACTIVITY, "synthetic": True} if synthetic else ACTIVITY
    older = {**OLDER, "metadata": {"trustedrouter_synthetic": "true"}} if synthetic else OLDER

    bare = json.loads(row_for(env, body).settle_body)
    told = json.loads(row_for(env, {**body, "activity": said}).settle_body)

    row = _generation(auth, told)
    assert row["created_at"], "the one field that is each row's own"
    want = {**_generation(auth, {**bare, **older}), "created_at": row["created_at"]}
    assert row == want
    assert row["app"] == ("TrustedRouter Synthetic" if synthetic else "Example App")
    assert row["synthetic"] is synthetic
    # Beside the request it says what it said before.
    assert {name: told[name] for name in bare} == bare


def test_the_drained_rows_hold_it(env: Any) -> None:
    store, db, _, _ = env
    body, auth, _ = prepare(env)
    assert call(env, {**body, "activity": ACTIVITY}).status_code == 202
    assert _drain_async()["outcomes"] == {"settled_now": 1}

    settled = store.get_gateway_authorization(auth.id)
    assert settled.finalized_cost_microdollars == 2
    generation = store.get_generation(settled.finalized_generation_id)
    assert generation.app == "Example App"
    assert generation.finish_reason == "tool_calls"
    assert (generation.elapsed_milliseconds, generation.first_token_milliseconds) == (1_234, 321)
    assert generation.speed_tokens_per_second == generation.tokens_completion / 1.234
    assert (generation.user, generation.session_id) == ("user-7", "session-7")
    assert generation.http_referer == "https://app.example/chat"
    assert generation.app_categories == ["cli-agent", "chat"]
    assert generation.gateway_request_id == REQUEST_ID
    assert {name: getattr(generation, f"client_{name}") for name in CLIENT if name != "v"} == {
        name: value for name, value in CLIENT.items() if name != "v"
    }


def test_a_settle_that_comes_again_is_the_first(env: Any) -> None:
    _, db, _, _ = env
    body, auth, _ = prepare(env)
    first = call(env, {**body, "activity": ACTIVITY})
    kept = copy.deepcopy(db.settle_outbox[(auth.id, "settle")])

    other = {"v": 1, "app": "Another App", "finish_reason": "stop", "elapsed_ms": 9}
    for again in ({**body, "activity": other}, body):
        answer = call(env, again)
        assert answer.status_code == first.status_code == 202
        told = json.loads(answer.body)["data"]
        assert told["acceptance"]["status"] == "duplicate"
        assert told["acceptance"]["payload_hash"] == json.loads(first.body)["data"]["acceptance"]["payload_hash"]
    assert db.settle_outbox[(auth.id, "settle")]["settle_body"] == kept["settle_body"]
    assert json.loads(kept["settle_body"])["app"] == "Example App"


def test_a_refund_takes_none_of_it(env: Any) -> None:
    body, _, _ = prepare(env, kind="refund")
    assert row_for(env, {**body, "activity": ACTIVITY}) == row_for(env, body)


@pytest.mark.parametrize("wrong", [
    {**ACTIVITY, "prompt": "hello"}, {**ACTIVITY, "elapsed_ms": 0}, {**ACTIVITY, "client": {"sdk": "no-such-word"}}, None,
])
def test_a_wrong_one_refuses_the_settle_whole(env: Any, wrong: Any) -> None:
    _, db, _, _ = env
    body, _, _ = prepare(env)
    with pytest.raises(HTTPException) as refused:
        call(env, {**body, "activity": wrong})
    assert refused.value.status_code == 400
    assert not db.settle_outbox
    assert call(env, body).status_code == 202


def test_the_wire_without_it_is_as_it_was(env: Any) -> None:
    assert "activity" not in WIRE
    body, _, _ = prepare(env)
    assert set(json.loads(row_for(env, body).settle_body)) == {
        "authorization_id", "selected_endpoint", "actual_input_tokens", "actual_output_tokens",
        "cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_tokens", "route_type", "streamed",
    }
