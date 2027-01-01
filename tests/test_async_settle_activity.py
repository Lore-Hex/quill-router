"""What an async-v1 settle says of its request beside what it used
(docs/design/async-settle-activity.md). The rules of the member itself are the
activity cases of fastpath/testdata/async_settle_bodies_v1.json, and the edge's
rows those of edge_settles_v1.json; here is what the router makes of it."""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import re
from typing import Any

import pytest
from fastapi import HTTPException

from tests.test_async_settle_handler import WIRE, _drain_async, call, env, prepare, row_for
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import async_settle_handler as handler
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
    said, bare = (dataclasses.asdict(row_for(env, sent)) for sent in ({**body, "activity": ACTIVITY}, body))
    for each_ones_own in ("next_attempt_at", "created_at"):  # by the clock
        assert said.pop(each_ones_own) and bare.pop(each_ones_own)
    assert said == bare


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


def _older(**said: Any) -> dict[str, Any]:
    """What the older wire's route keeps of a request."""
    body = gateway._settle_body_with_safe_attribution(
        GatewaySettleRequest(authorization_id="auth-v1", app="Example App", **said), "auth-v1")
    return gateway._settle_body_with_safe_client_context(body, "auth-v1")


@pytest.mark.parametrize(("address", "kept"), [
    ("https://app.example/chat", True), ("HTTPS://App.Example", True), ("http://app.example:8443?a=b#c", True),
    ("https://user:word@app.example/", True), ("https://[2001:db8::1]:8443/", True),
    ("https://b\u00fccher.example/\u00e9", True), ("https://app.example/a line", True),
    (" https://app.example/ ", True), ("https://app.example/\u3000\n", True),
    # A host of space alone, which is none once that is taken off.
    ("https://a-private-text@ ", False), ("https:// ", False), ("https://\u00a0", False),
    ("a line of a letter", False), ("", False), ("app.example/chat", False), ("ftp://app.example/", False),
    ("javascript:alert(1)", False), ("https:///chat", False), ("https://", False), ("https://[2001:db8::1/", False),
    ("https://app.example:65536/", False), ("https://app.example:port/", False),
])
def test_an_address_is_kept_as_the_older_wire_keeps_it(env: Any, address: str, kept: bool) -> None:
    assert _older(http_referer=address).get("http_referer") == (address.strip() if kept else None)

    body, _, _ = prepare(env)
    said = {**body, "activity": {**ACTIVITY, "http_referer": address}}
    if kept:
        assert json.loads(row_for(env, said).settle_body)["http_referer"] == address.strip()
    else:
        with pytest.raises(HTTPException) as refused:
            handler.parse(json.dumps(said).encode())
        assert refused.value.status_code == 400


def test_space_at_the_ends_is_taken_off_as_the_older_wire_does(env: Any) -> None:
    def spaced(value: Any) -> Any:
        if isinstance(value, dict):
            return {name: spaced(each) for name, each in value.items()}
        if isinstance(value, list):
            return [spaced(each) for each in value]
        return f"\u2003{value} \n" if isinstance(value, str) else value

    body, _, _ = prepare(env)
    kept = json.loads(row_for(env, {**body, "activity": {**spaced(ACTIVITY), "client": CLIENT}}).settle_body)
    assert kept == json.loads(row_for(env, {**body, "activity": ACTIVITY}).settle_body)
    names = ("user", "session_id", "http_referer", "gateway_request_id")
    older = _older(**{name: spaced(OLDER[name]) for name in names})
    assert [kept[name] for name in names] == [older[name] for name in names] == [OLDER[name] for name in names]
    with pytest.raises(HTTPException) as refused:  # a name of space alone is none
        handler.parse(json.dumps({**body, "activity": {**ACTIVITY, "app": " \t"}}).encode())
    assert refused.value.status_code == 400


def test_the_older_wire_keeps_the_same_client() -> None:
    kept = _older(client=CLIENT, gateway_request_id=REQUEST_ID)
    assert kept["client"] == CLIENT and kept["gateway_request_id"] == REQUEST_ID


# As deep as Python reads and can't write again, and deeper than it reads.
@pytest.mark.parametrize("depth", [900, 5_000, 200_000])
def test_one_that_is_too_deep_is_refused_as_any_other(env: Any, depth: int) -> None:
    body, _, _ = prepare(env)
    said = json.dumps({**body, "activity": {**ACTIVITY, "client": "deep"}})
    deep = said.replace('"deep"', '{"sdk": ' * depth + "1" + "}" * depth)
    assert deep != said
    with pytest.raises(HTTPException) as refused:
        handler.parse(deep.encode())
    assert refused.value.status_code == 400


@pytest.mark.parametrize("purpose", ["synthetic_monitoring", "something_else"])
@pytest.mark.parametrize("said", [True, False])
def test_our_monitors_rows_are_marked_when_its_settle_says_something(env: Any, purpose: str, said: bool) -> None:
    store, _, _, _ = env
    body, auth, _ = prepare(env, authorize={"tags": {"purpose": purpose}})
    assert call(env, {**body, "activity": ACTIVITY} if said else body).status_code == 202
    assert _drain_async()["outcomes"] == {"settled_now": 1}

    generation = store.get_generation(store.get_gateway_authorization(auth.id).finalized_generation_id)
    monitors = said and purpose == "synthetic_monitoring"
    assert generation.synthetic is monitors
    # Without a word of its request it is the row that every node writes.
    assert generation.app == (
        "TrustedRouter Synthetic" if monitors else "Example App" if said else "TrustedRouter Gateway")
    assert generation.elapsed_milliseconds == (1_234 if said else None)


def test_no_log_has_a_word_of_it(env: Any, caplog: pytest.LogCaptureFixture) -> None:
    # Words that no id has, and numbers that stand alone nowhere else.
    mark = "zebra-heron"
    private: dict[str, Any] = {
        "v": 1, "app": f"{mark} app", "finish_reason": f"{mark}-reason", "elapsed_ms": 7_431_907, "first_token_ms": 6_052_813,
        "user": f"{mark} user", "session_id": f"{mark} session", "http_referer": f"https://{mark}.example/",
        "app_categories": [mark], "gateway_request_id": "rlog_" + "7431" * 8,
        "client": {"sdk": "openai-python", "sdk_version": "7431.7431.7431", "runtime": f"node/{mark}"},
    }
    wrong = [
        *({**private, name: [mark, 7_431_907]} for name in private),
        {**private, "http_referer": f"{mark} said"}, {**private, mark: 1},
        {**private, "client": {"sdk": mark}}, {**private, "client": {mark: 1}},
    ]
    words = re.compile("|".join([
        mark, "openai-python", re.escape("7431.7431.7431"), "rlog_" + "7431" * 8,
        r"(?<![\w.])(?:7431907|7431\.907|6052813|6052\.813)(?![\w.])"]))
    for each in (*private.values(), *private["client"].values(), 7431.907, 6052.813):
        assert each == 1 or words.search(str(each)), each
    ordinary = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
    body, _, _ = prepare(env)
    with caplog.at_level(logging.DEBUG):
        for activity in wrong:
            with pytest.raises(HTTPException) as refused:
                call(env, {**body, "activity": activity})
            assert refused.value.status_code == 400
            assert not words.search(str(refused.value.detail))
        assert call(env, {**body, "activity": private}).status_code == 202
        assert _drain_async()["outcomes"] == {"settled_now": 1}  # by the worker
        another, _, _ = prepare(env)  # and by the request itself
        assert call(env, {**another, "activity": private}, synchronous=True).status_code == 200
    # A line as it is written, with its error, and what it was given beside that.
    said = "\n".join(
        f"{logging.Formatter().format(record)} { {name: value for name, value in record.__dict__.items() if name not in ordinary} }"
        for record in caplog.records)
    assert "async_settle" in said, "nothing was logged at all"
    assert not words.search(said)


def test_the_wire_without_it_is_as_it_was(env: Any) -> None:
    assert "activity" not in WIRE
    body, _, _ = prepare(env)
    assert set(json.loads(row_for(env, body).settle_body)) == {
        "authorization_id", "selected_endpoint", "actual_input_tokens", "actual_output_tokens",
        "cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_tokens", "route_type", "streamed",
    }
