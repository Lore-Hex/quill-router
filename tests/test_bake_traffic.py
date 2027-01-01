"""scripts/fastpath/bake_traffic.py: what it sends, and when it stops."""

from __future__ import annotations

import base64
import copy
import http.client
import importlib.util
import io
import itertools
import json
import runpy
import signal
import socket
import ssl
import struct
import sys
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts/fastpath/bake_traffic.py"
_SPEC = importlib.util.spec_from_file_location("bake_traffic", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
bake = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = bake
_SPEC.loader.exec_module(bake)

URL = "data:image/png;base64," + bake.picture()
ARGUMENTS = json.dumps({"city": "Oslo"})
SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}


def model(name: str, modalities: tuple[str, ...] = ("text", "image"), parameters: tuple[str, ...] = ("tools",)) -> dict[str, Any]:
    return {"id": name, "context_length": 131_072, "architecture": {"input_modalities": list(modalities)}, "supported_parameters": list(parameters)}


def test_a_picture_is_a_red_png() -> None:
    raw = base64.b64decode(bake.picture())
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    at, chunks = 8, {}
    while at < len(raw):
        size, kind = struct.unpack(">I4s", raw[at:at + 8])
        data = raw[at + 8:at + 8 + size]
        assert struct.unpack(">I", raw[at + 8 + size:at + 12 + size]) == (zlib.crc32(kind + data),)
        chunks[kind] = data
        at += 12 + size
    assert list(chunks) == [b"IHDR", b"IDAT", b"IEND"]
    assert struct.unpack(">IIBBBBB", chunks[b"IHDR"]) == (32, 32, 8, 2, 0, 0, 0)
    assert zlib.decompress(chunks[b"IDAT"]) == (b"\0" + bytes((200, 30, 30)) * 32) * 32


def test_a_tool_result_in_each_form() -> None:
    chat = bake.body("chat", "a/b", "tool_result", True, 7)
    assert chat == {
        "model": "a/b", "max_tokens": 400, "stream": True, "stream_options": {"include_usage": True},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "What is the weather in Oslo?"}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_7", "type": "function", "function": {"name": "weather", "arguments": ARGUMENTS}}]},
            {"role": "tool", "tool_call_id": "call_7", "content": "Snow, 2 below zero."},
        ],
        "tools": [{"type": "function", "function": {"name": "weather", "description": "The weather of a city.", "parameters": SCHEMA}}],
    }
    assert bake.body("responses", "a/b", "tool_result", False, 7) == {
        "model": "a/b", "max_output_tokens": 400, "stream": False,
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "What is the weather in Oslo?"}]},
            {"type": "function_call", "call_id": "call_7", "name": "weather", "arguments": ARGUMENTS},
            {"type": "function_call_output", "call_id": "call_7", "output": "Snow, 2 below zero."},
        ],
        "tools": [{"type": "function", "strict": False, "name": "weather", "description": "The weather of a city.", "parameters": SCHEMA}],
    }
    assert bake.body("messages", "a/b", "tool_result", False, 7) == {
        "model": "a/b", "max_tokens": 400, "stream": False,
        "messages": [
            {"role": "user", "content": "What is the weather in Oslo?"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_7", "name": "weather", "input": {"city": "Oslo"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_7", "content": "Snow, 2 below zero."}]},
        ],
        "tools": [{"name": "weather", "description": "The weather of a city.", "input_schema": SCHEMA}],
    }


def test_a_picture_and_a_system_text_in_each_form() -> None:
    asked = {"type": "text", "text": "Which colour is this?"}
    source = {"type": "base64", "media_type": "image/png", "data": bake.picture()}
    assert bake.body("chat", "a/b", "picture", False, 0)["messages"] == [
        {"role": "user", "content": [asked, {"type": "image_url", "image_url": {"url": URL}}]}]
    assert bake.body("responses", "a/b", "picture", False, 0)["input"] == [
        {"role": "user", "content": [{**asked, "type": "input_text"}, {"type": "input_image", "image_url": URL, "detail": "auto"}]}]
    assert bake.body("messages", "a/b", "picture", False, 0)["messages"] == [
        {"role": "user", "content": [asked, {"type": "image", "source": source}]}]
    inside = bake.body("messages", "a/b", "picture_result", False, 0)
    assert [message["role"] for message in inside["messages"]] == ["user", "assistant", "user"] and inside["tools"][0]["name"] == "weather"
    assert inside["messages"][1]["content"] == [{"type": "tool_use", "id": "call_0", "name": "weather", "input": {"city": "Oslo"}}]
    assert inside["messages"][2]["content"] == [{"type": "tool_result", "tool_use_id": "call_0", "content": [{"type": "image", "source": source}]}]

    assert bake.body("chat", "a/b", "turns", False, 0)["messages"][0] == {"role": "system", "content": "Be brief."}
    answers = bake.body("responses", "a/b", "turns", False, 0)
    assert answers["instructions"] == "Be brief." and answers["input"][1] == {"role": "assistant", "content": "Done."}
    assert bake.body("messages", "a/b", "turns", False, 0)["system"] == [
        {"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}]


def test_only_what_a_model_takes_is_asked_of_it() -> None:
    everything = {(shape, stream) for shape in bake.SHAPES for stream in (False, True)}
    asked = bake.kinds(["messages"], [model("a/all")])
    assert {(shape, stream) for _, _, shape, stream in asked} == everything and len(asked) == len(everything)
    for route in ("chat", "responses"):
        asked = bake.kinds([route], [model("a/all")])
        assert sorted(asked) == sorted((route, "a/all", shape, stream) for shape, stream in everything if shape != "picture_result")
    assert {shape for _, _, shape, _ in bake.kinds(["messages"], [model("a/text", ("text",))])} == {
        "short", "cut_off", "long", "turns", "tool", "tool_result"}
    assert {shape for _, _, shape, _ in bake.kinds(["messages"], [model("a/no-tools", parameters=())])} == {
        "short", "cut_off", "long", "turns", "picture"}
    assert {shape for _, _, shape, _ in bake.kinds(["messages"], [model("a/all")], ["picture", "tool"])} == {
        "short", "cut_off", "long", "turns", "tool_result", "picture_result"}


@pytest.mark.parametrize(("context", "long"), [(2048, False), (4095, False), (4096, True), (None, False), ("none", False)])
def test_the_long_one_goes_where_it_fits(context: Any, long: bool) -> None:
    row = {**model("a/b"), "context_length": context}
    if context == "none":
        del row["context_length"]
    rest = set(bake.SHAPES) - {"long"}
    for route in ("chat", "responses", "messages"):
        asked = {shape for _, _, shape, _ in bake.kinds([route], [row])}
        assert asked == (rest if route == "messages" else rest - {"picture_result"}) | ({"long"} if long else set())
        for stream in (False, True):
            # Plain words and the JSON around them have more than two and a half characters a token.
            request = bake.body(route, "a/b", "long", stream, 3)
            assert len(json.dumps(request)) / 2.5 + 400 < bake.LONG_CONTEXT


def test_no_answer_can_be_long() -> None:
    for route, limit in (("chat", "max_tokens"), ("responses", "max_output_tokens"), ("messages", "max_tokens")):
        for shape, stream in itertools.product(bake.SHAPES, (False, True)):
            if shape != "picture_result" or route == "messages":
                assert bake.body(route, "a/b", shape, stream, 0)[limit] == (24 if shape == "cut_off" else 400)


def test_each_kind_is_what_it_is_called() -> None:
    def ask(shape: str, n: int = 0) -> dict[str, Any]:
        body: dict[str, Any] = bake.body("messages", "a/b", shape, False, n)
        return body

    assert ask("short")["messages"] == [{"role": "user", "content": "Name one tree, and nothing else."}]
    assert ask("short", 1)["messages"] != ask("short")["messages"]
    assert "system" not in ask("short") and "tools" not in ask("short")
    # Long enough that a provider keeps it (1,024 tokens and more), and the same each time.
    long, again = ask("long"), ask("long", 1)
    assert len(long["system"][0]["text"]) > 6000 and long["system"] == again["system"] and long["messages"] != again["messages"]
    assert bake.body("chat", "a/b", "cut_off", True, 0)["max_tokens"] == bake.body("responses", "a/b", "cut_off", True, 0)["max_output_tokens"] == 24
    assert ask("cut_off")["max_tokens"] == 24 and "page" in ask("cut_off")["messages"][0]["content"]
    for route, most in (("chat", "max_tokens"), ("responses", "max_output_tokens"), ("messages", "max_tokens")):
        shapes = [shape for shape in bake.SHAPES if shape != "cut_off" and (route == "messages" or shape != "picture_result")]
        assert {bake.body(route, "a/b", shape, False, 0)[most] for shape in shapes} == {400}
    assert "weather" in ask("tool")["messages"][0]["content"] and len(ask("tool")["messages"]) == 1
    for route, tool in (("chat", ("function", "parameters")), ("responses", ("strict", "parameters")), ("messages", ("name", "input_schema"))):
        [given] = bake.body(route, "a/b", "tool", False, 0)["tools"]
        assert tool[0] in given and tool[1] in given.get("function", given)
    assert [message["role"] for message in ask("turns")["messages"]] == ["user", "assistant", "user"]
    assert [(message["role"], message["content"]) for message in bake.body("chat", "a/b", "turns", False, 0)["messages"]] == [
        ("system", "Be brief."), *((role, [{"type": "text", "text": text}]) for role, text in (
            ("user", "Name one tree, and nothing else."), ("assistant", "Done."), ("user", "And another.")))]


@pytest.mark.parametrize("route", ["chat", "responses", "messages"])
def test_a_stream_is_asked_for_or_not(route: str) -> None:
    streamed, whole = (bake.body(route, "a/b", "short", stream, 0) for stream in (True, False))
    assert streamed.pop("stream") is True and whole.pop("stream") is False
    assert streamed.pop("stream_options", None) == ({"include_usage": True} if route == "chat" else None)
    assert streamed == whole


def test_every_kind_has_its_turn() -> None:
    of = bake.kinds(["chat", "responses", "messages"], [model("a/b"), model("c/d", ("text",))])
    assert {(route, name) for route, name, _, _ in of} == set(itertools.product(("chat", "responses", "messages"), ("a/b", "c/d")))
    turns = list(itertools.islice(bake.in_turn(of, 3), 3 * len(of)))
    rounds = [turns[n * len(of): (n + 1) * len(of)] for n in range(3)]
    assert all(Counter(one) == dict.fromkeys(of, 1) for one in rounds) and all(a != b for a, b in itertools.combinations(rounds, 2))
    assert turns == list(itertools.islice(bake.in_turn(of, 3), 3 * len(of)))
    assert turns != list(itertools.islice(bake.in_turn(of, 4), 3 * len(of)))


COST = {"total_cost_microdollars": 12}
# The other place where a reply says it, as the wire contract has it (docs/design/async-settle-outbox-v1.md 3.2).
SETTLEMENTS = Path(__file__).resolve().parent / "fixtures/async_settlement"
SETTLED = {**json.loads((SETTLEMENTS / "pending_v1.json").read_text())["data"]["trusted_router_settlement"], "cost_microdollars": 12}
CUT_OFF = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}


def stream(*events: Any, done: bool = True) -> str:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + ("data: [DONE]\n\n" if done else "")


CHAT = ({"choices": [{"delta": {"content": "Oak"}, "finish_reason": None}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]})
DELTA = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": COST}


@pytest.mark.parametrize(("route", "text"), [
    ("chat", stream(*CHAT, {"choices": [], "usage": {"total_cost_microdollars": 3}}, {"choices": [], "usage": COST})),
    ("responses", stream({"type": "trusted_router.settlement", "usage": COST, "trusted_router_settlement": SETTLED},
                         {"type": "response.completed", "response": {"status": "completed"}}, done=False)),
    ("responses", stream({"type": "response.incomplete", "response": {**CUT_OFF, "usage": COST}}, done=False)),
    ("responses", stream({"type": "response.created", "response": {"status": "in_progress", "error": None}}, {"type": "response.output_text.delta", "delta": "Oak"},
                         {"type": "response.completed", "response": {"status": "completed", "usage": COST}}, done=False)),
    ("messages", ": still here\n\nevent: message_delta\n" + stream(DELTA, {"type": "message_stop"}, done=False)),
    ("messages", stream({**DELTA, "usage": {"output_tokens": 5}, "trusted_router_settlement": {"was": COST, "cost_microdollars": 12}}, {"type": "message_stop"}, done=False)),
])
def test_a_whole_stream(route: str, text: str) -> None:
    assert bake.read(route, True, 200, text) == bake.Reply(200, True, 12)
    if route == "responses":  # which says [DONE] after its last event
        assert bake.read(route, True, 200, text + "data: [DONE]\n\n") == bake.Reply(200, True, 12)
    assert bake.read(route, True, 200, text.replace("\n", "\r\n")) == bake.Reply(200, True, 12)
    # Broken off anywhere before its end it is no answer, and it has cost what it said by then.
    told = text.index("\n", text.index(json.dumps(COST)))
    for end in range(len(text.rstrip())):
        cut = bake.read(route, True, 200, text[:end])
        assert not cut.whole and (cut.cost == 12 if end >= told else cut.cost in (None, 3)), text[:end]
    if route == "responses":  # whose last event has already ended it
        assert bake.read(route, True, 200, text + "data: [DO") == bake.Reply(200, True, 12)


@pytest.mark.parametrize(("route", "reply"), [
    ("chat", {"choices": [{"finish_reason": "length"}], "usage": COST}),
    ("responses", {"status": "completed", "error": None, "usage": COST}),
    ("responses", {**CUT_OFF, "usage": COST}),
    ("messages", {"type": "message", "stop_reason": "max_tokens", "usage": COST}),
])
def test_a_whole_reply(route: str, reply: dict[str, Any]) -> None:
    assert bake.read(route, False, 200, json.dumps(reply)) == bake.Reply(200, True, 12)
    assert bake.read(route, False, 200, json.dumps(reply)[:-1]) == bake.Reply(200, False, None)
    assert bake.read(route, False, 200, json.dumps({**reply, "error": {"message": "x"}})) == bake.Reply(200, False, 12)
    assert bake.read(route, False, 200, json.dumps({**reply, "usage": {"total_cost_microdollars": 0}})).cost == 0
    assert bake.read(route, False, 200, json.dumps({**reply, "usage": {}})) == bake.Reply(200, True, None)
    assert bake.read(route, False, 200, json.dumps({"usage": COST})) == bake.Reply(200, False, 12)
    for wrong in (-1, 12.0, "12", True, None):
        assert bake.read(route, False, 200, json.dumps({**reply, "usage": {"total_cost_microdollars": wrong}})).cost is None
        assert bake.read(route, False, 200, json.dumps({**reply, "usage": {"cost_microdollars": wrong}})).cost is None
        assert bake.read(route, False, 200, json.dumps({**reply, "usage": {"total_cost_microdollars": wrong, "cost_microdollars": 7}})).cost == 7
    # Under its other name, where it stands alone.
    assert bake.read(route, False, 200, json.dumps({**reply, "usage": {"cost_microdollars": 7}})) == bake.Reply(200, True, 7)
    assert bake.read(route, False, 200, json.dumps({**reply, "usage": {**COST, "cost_microdollars": 7}})) == bake.Reply(200, True, 12)


@pytest.mark.parametrize("name", ["pending", "settled"])
def test_a_settlement_says_the_cost_too(name: str) -> None:
    settled = json.loads((SETTLEMENTS / f"status_{name}_v1.json").read_text())["data"]
    assert settled["trusted_router_settlement"]["cost_microdollars"] == 2
    ends: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {"chat": ({"id": "a", "choices": []}, CHAT[1]), "responses": (
        {"type": "trusted_router.settlement"}, {"type": "response.completed", "response": {"status": "completed"}})}
    for route, (event, end) in ends.items():
        event = {**event, **settled}
        assert bake.read(route, True, 200, stream(event, end)) == bake.Reply(200, True, 2)
        assert bake.read(route, True, 200, stream(event, done=False)) == bake.Reply(200, False, 2)
        # One charge, however often it is said.
        for more in ([{**event, "usage": {"total_cost_microdollars": 2}}], [{**event, "usage": {"cost_status": "pending"}}],
                     [event, event], [event, {"usage": {"total_cost_microdollars": 2}}]):
            assert bake.read(route, True, 200, stream(*more, end)) == bake.Reply(200, True, 2)
        assert bake.read(route, True, 200, stream(event, {"error": {"type": "server_error"}})) == bake.Reply(200, False, 2)
    assert bake.read("responses", False, 200, json.dumps({"status": "completed", **settled})) == bake.Reply(200, True, 2)
    for wrong in (-1, 2.0, "2", True, None):
        assert bake.read("responses", False, 200, json.dumps({"status": "completed", "trusted_router_settlement": {"cost_microdollars": wrong}})).cost is None


@pytest.mark.parametrize("error", [{}, "", 0, False, {"message": "x"}])
def test_an_error_that_says_nothing_is_one_too(error: Any) -> None:
    for event in ({"error": error}, {"choices": [{"delta": {}, "error": error}]}, {"response": {"error": error}}):
        assert bake.read("chat", True, 200, stream(*CHAT, event, {"choices": [], "usage": COST})) == bake.Reply(200, False, 12)
    none = {"error": None, "tr_finish_reason": None}
    fine: tuple[Any, ...] = ({**CHAT[0], **none}, {"choices": [{"delta": {}, "finish_reason": "stop", **none}]}, {"choices": [], "usage": COST})
    assert bake.read("chat", True, 200, stream(*fine)) == bake.Reply(200, True, 12)


@pytest.mark.parametrize("reason", ["", False, 0])
def test_a_reason_of_ours_that_says_nothing_is_one_too(reason: Any) -> None:
    end = {"choices": [{"delta": {}, "finish_reason": "stop", "tr_finish_reason": reason}], "usage": COST}
    assert bake.read("chat", True, 200, stream(end)) == bake.read("chat", False, 200, json.dumps(end)) == bake.Reply(200, False, 12)


ENDS = {"chat": stream(*CHAT, {"choices": [], "usage": COST}), "messages": stream(DELTA, {"type": "message_stop"}, done=False),
        "responses": stream({"type": "trusted_router.settlement", "usage": COST}, {"type": "response.completed", "response": {"status": "completed"}})}


@pytest.mark.parametrize("route", ["chat", "responses", "messages"])
def test_an_error_by_its_name_alone_is_one(route: str) -> None:
    """The gateway writes one so, and its data need not say it."""
    events = ENDS[route].split("\n\n")[:-1]
    for data in ('{"message": "failed"}', '{"type": "ping"}', "failed", "[DONE]"):
        for at in range(len(events) + 1):
            for error in (f"event: error\ndata: {data}", f"data: {data}\nevent:error", "event: error", "event: error\ndata", "event: response.failed\ndata: {}", "event: response.failed"):
                text = "\n\n".join([*events[:at], error, *events[at:], ""])
                assert bake.read(route, True, 200, text) == bake.Reply(200, False, 12), text
                assert bake.read(route, True, 200, text.replace("\n", "\r\n")) == bake.Reply(200, False, 12), text
    # A name belongs to one event, and one of another name without data is none.
    for harmless in ("event: ping\n\n", "event: ping\ndata: {}\n\n", "event: errors\ndata: {}\n\n"):
        assert bake.read(route, True, 200, harmless + ENDS[route]) == bake.Reply(200, True, 12)


@pytest.mark.parametrize("route", ["chat", "responses", "messages"])
def test_what_cannot_be_read_in_the_middle_is_no_answer(route: str) -> None:
    events = ENDS[route].split("\n\n")[:-1]
    for data in ("{", "[]", "7", "null", "upstream failed", "[DONE]", None):
        for at in range(len(events)):
            text = "\n\n".join([*events[:at], "data" if data is None else f"data: {data}", *events[at:], ""])
            assert bake.read(route, True, 200, text) == bake.Reply(200, False, 12), text
    # An event may be written on more than one line.
    two = ENDS[route].replace('": ', '":\ndata: ', 1)
    assert two.count("data: ") == ENDS[route].count("data: ") + 1
    for text in (two, two.replace("\n", "\r\n")):
        assert bake.read(route, True, 200, text) == bake.Reply(200, True, 12)


def test_a_line_ends_where_a_stream_has_it() -> None:
    """A text may hold what Python takes for the end of a line."""
    text = stream({"choices": [{"delta": {"content": "Oak\u0085\u2028"}, "finish_reason": "stop"}], "usage": COST})
    raw = text.replace("\\u0085", "\u0085").replace("\\u2028", "\u2028")
    assert len(raw.splitlines()) > len(text.splitlines())
    assert bake.read("chat", True, 200, raw) == bake.Reply(200, True, 12)


@pytest.mark.parametrize("reason", ["stop", "length", "tool_calls"])
def test_the_ends_of_a_chat_answer(reason: str) -> None:
    choice = {"choices": [{"delta": {}, "finish_reason": reason}], "usage": COST}
    assert bake.read("chat", True, 200, stream(choice)) == bake.read("chat", False, 200, json.dumps(choice)) == bake.Reply(200, True, 12)


@pytest.mark.parametrize("reason", ["end_turn", "max_tokens", "stop_sequence", "tool_use"])
def test_the_ends_of_a_claude_style_answer(reason: str) -> None:
    streamed = stream({**DELTA, "delta": {"stop_reason": reason}}, {"type": "message_stop"}, done=False)
    whole = json.dumps({"type": "message", "stop_reason": reason, "usage": COST})
    assert bake.read("messages", True, 200, streamed) == bake.read("messages", False, 200, whole) == bake.Reply(200, True, 12)


def test_a_reply_that_names_no_end_is_not_whole() -> None:
    for route, reply in (("chat", {"choices": [{"finish_reason": None}]}), ("chat", {"choices": [{"finish_reason": "overloaded_error"}]}),
                         ("chat", {"choices": []}), ("chat", {"choices": [{"finish_reason": "stop", "error": {"code": 1}}]}),
                         ("messages", {"type": "message", "stop_reason": "overloaded_error"}), ("messages", {"stop_reason": "end_turn"}),
                         ("chat", {"choices": ["stop"]}), ("messages", {"type": "message", "stop_reason": None}),
                         ("responses", {"status": "in_progress"}), ("responses", {"status": "incomplete", "incomplete_details": None})):
        assert bake.read(route, False, 200, json.dumps({**reply, "usage": COST})) == bake.Reply(200, False, 12)


@pytest.mark.parametrize(("route", "text"), [
    ("chat", stream({"choices": [], "usage": COST}, {"error": {"message": "upstream"}})),
    ("chat", stream(*CHAT, {"choices": [], "usage": COST, "error": {"message": "late"}})),
    ("chat", stream({"choices": [], "usage": COST})),
    ("chat", stream({"choices": [{"delta": {}, "finish_reason": "overloaded_error"}], "usage": COST})),
    ("chat", stream(*CHAT, {"choices": [{"delta": {}, "finish_reason": "error"}], "usage": COST})),
    ("chat", stream({"choices": [{"finish_reason": "stop"}, {"finish_reason": "error"}], "usage": COST})),
    ("chat", stream(*CHAT, {"choices": [{"delta": {}, "finish_reason": "stop", "tr_finish_reason": "heartbeat_lost"}], "usage": COST})),
    ("chat", stream(*CHAT, {"choices": [{"delta": {}, "error": {"message": "late"}}], "usage": COST})),
    ("responses", stream({"type": "response.completed", "response": {"status": "completed", "error": {"code": "x"}, "usage": COST}})),
    ("responses", stream({"type": "response.output_text.done"}, {"type": "trusted_router.settlement", "usage": COST})),
    ("messages", stream({**DELTA, "delta": {"stop_reason": "overloaded_error"}}, {"type": "message_stop"}, done=False)),
    ("messages", stream({"type": "message_stop", "usage": COST}, done=False)),
    ("chat", stream({"choices": [], "usage": {"total_cost_microdollars": 3}}, {"choices": ["stop"], "usage": COST})),
    ("responses", stream({"type": "response.failed", "response": {"status": "failed", "usage": COST}})),
    ("responses", stream({"type": "response.failed", "response": {"usage": COST}}, {"type": "response.completed", "response": {"status": "completed"}})),
    ("responses", stream({"type": "trusted_router.settlement", "usage": COST}, {"type": "response.completed"})),
    ("responses", stream({"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "heartbeat_lost"}, "usage": COST}})),
    ("messages", stream(DELTA, {"type": "error", "error": {"type": "api_error"}}, done=False)),
    ("messages", stream(DELTA, {"type": "error"}, {"type": "message_stop"}, done=False)),
])
def test_a_stream_that_failed_is_no_answer_and_still_costs(route: str, text: str) -> None:
    assert bake.read(route, True, 200, text) == bake.Reply(200, False, 12)


@pytest.mark.parametrize("name", ["chat_heartbeat_lost", "chat_cap", "responses_heartbeat_lost", "responses_cap_text"])
def test_the_repositorys_own_streams_that_the_gateway_ended_are_no_answers(name: str) -> None:
    ended = Path(__file__).resolve().parent / f"fixtures/stage_d/terminals/{name}.sse"
    assert not bake.read(name.split("_")[0], True, 200, ended.read_text()).whole


@pytest.mark.parametrize(("text", "error"), [
    ('{"error": {"type": "rate_limited", "message": "secret"}}', "rate_limited"),
    ('{"error": {"type": "Bearer sk-secret"}}', ""), ('{"error": {"type": "sk-tr-v1-secret"}}', ""), ('{"error": {"type": "rate_limited sk-secret"}}', ""),
    ('{"error": {"type": "stra\u00dfe"}}', ""), ('{"error": {"type": 7}}', ""), ('{"error": "secret"}', ""), ("<html>secret", ""), ("", ""),
])
def test_a_refusal_is_known_by_its_type_alone(text: str, error: str) -> None:
    assert bake.read("chat", True, 429, text) == bake.Reply(429, False, None, error)


def test_a_type_is_no_longer_than_one_is() -> None:
    for length, error in ((60, "a" * 60), (61, "")):
        assert bake.read("chat", False, 400, json.dumps({"error": {"type": "a" * length}})) == bake.Reply(400, False, None, error)


KIND = ("messages", "a/b", "short", False)


class Service:
    """A clock, and a service whose answers take `takes` seconds of it each."""

    def __init__(self, takes: Any = 1.0, replies: Any = None) -> None:
        self.now, self.starts, self.lines, self.asked = 100.0, [], [], []  # type: ignore[var-annotated]
        self.takes = iter(takes) if isinstance(takes, list) else itertools.repeat(takes)
        self.replies = replies or itertools.repeat(bake.Reply(200, True, 10))

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now += seconds

    def send(self, route: str, stream: bool, body: dict[str, Any]) -> Any:
        self.asked.append((route, stream, body))
        self.starts.append(round(self.now - 100, 6))
        self.now += next(self.takes)
        return next(self.replies)

    def run(self, turns: Any = None, **limits: Any) -> tuple[Counter[str], bool]:
        result: tuple[Counter[str], bool] = bake.run(
            turns or itertools.repeat(KIND), self.send, clock=lambda: self.now, sleep=self.sleep, say=self.lines.append,
            **{"every": 5.0, "seconds": 20.0, "most_microdollars": 10**6, **limits})
        return result


def test_one_starts_every_so_often_until_the_time_is_over() -> None:
    service = Service()
    counts, well = service.run()
    assert service.starts == [0, 5, 10, 15] and well and service.lines == []
    assert counts == {"sent": 4, "status 200": 4, "answered": 4, "answered messages short whole": 4, "microdollars": 40}


def test_each_turn_is_sent_as_it_is() -> None:
    service = Service()
    turns = [("messages", "a/b", "short", False), ("chat", "c/d", "tool", True), ("responses", "a/b", "cut_off", True)]
    counts, _ = service.run(itertools.cycle(turns), seconds=15.0)
    assert service.asked == [(route, stream, bake.body(route, name, shape, stream, n))
                             for n, (route, name, shape, stream) in enumerate(turns)]
    assert [body["model"] for _, _, body in service.asked] == ["a/b", "c/d", "a/b"]
    assert counts["answered chat tool streamed"] == counts["answered responses cut_off streamed"] == 1 and counts["microdollars"] == 30


def test_the_time_ends_a_wait_too() -> None:
    service = Service()
    service.run(every=3600.0, seconds=6.0)
    assert service.starts == [0] and service.now == 106


def test_two_never_start_closer_than_every() -> None:
    service = Service(takes=[9.99, 0.1, 12.0, 0.1, 0.1])
    service.run(seconds=32.0)
    assert service.starts == [0, 9.99, 14.99, 26.99, 31.99]


def test_the_next_one_waits_as_long_as_the_gateway_asks() -> None:
    """From the answer on, and for that one alone. The time still ends the run."""
    fine = bake.Reply(200, True, 10)
    service = Service(replies=iter([bake.Reply(429, False, None, "rate_limited", wait=60), fine, bake.Reply(503, False, None, wait=2), fine, fine]))
    counts, well = service.run(seconds=80.0)
    assert service.starts == [0, 61, 66, 71, 76] and well and counts["sent"] == 5
    assert service.lines == ["not answered: messages short whole a/b status 429 rate_limited (wait 60 seconds)",
                             "not answered: messages short whole a/b status 503 (wait 2 seconds)"]
    # One that was answered can ask for it too.
    answered = Service(replies=iter([bake.Reply(200, True, 10, wait=30), fine, fine]))
    counts, _ = answered.run(seconds=40.0)
    assert answered.starts == [0, 31, 36] and counts["answered"] == 3 and not answered.lines
    long = Service(replies=itertools.repeat(bake.Reply(429, False, None, wait=86_400)))
    counts, well = long.run(seconds=80.0)
    assert long.starts == [0] and long.now == 180 and well and counts["sent"] == 1


def test_what_it_takes_to_choose_a_request_moves_no_start() -> None:
    service = Service(takes=0.0)

    def slow() -> Any:
        while True:
            service.now += 4.0
            yield KIND

    service.run(slow(), seconds=23.0)
    assert service.starts == [4, 9, 14, 19]
    late = Service(takes=0.0)

    def slower() -> Any:
        yield KIND
        late.now += 12.0
        yield KIND

    late.run(slower(), seconds=11.0)
    assert late.starts == [0]


def test_nor_does_what_it_takes_to_make_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also not past the end."""
    service, made = Service(takes=0.0), bake.body

    def slow(*of: Any) -> Any:
        service.now += 4.0
        return made(*of)

    monkeypatch.setattr(bake, "body", slow)
    service.run(seconds=23.0)
    assert service.starts == [4, 9, 14, 19]


@pytest.mark.parametrize("most", [1200, 1000])
def test_the_money_ends_it(most: int) -> None:
    service = Service(replies=itertools.repeat(bake.Reply(200, True, 400)))
    counts, well = service.run(most_microdollars=most, seconds=1000.0)
    assert counts["sent"] == 3 and counts["microdollars"] == 1200 and well


@pytest.mark.parametrize("reply", [bake.Reply(200, True, None), bake.Reply(200, False, None), bake.Reply(503, False, None), bake.Reply(302, False, None), bake.Reply(0, False, None)])
def test_costs_that_nobody_told_end_it(reply: Any) -> None:
    assert bake.UNTOLD == 5
    fine = bake.Reply(200, True, 10)
    service = Service(replies=iter([fine, reply, fine, reply, reply, fine, reply, reply, fine]))
    counts, well = service.run(seconds=1000.0)
    assert not well and counts["sent"] == 8 and counts["no cost told"] == 5 and counts["microdollars"] == 30


def test_what_failed_costs_what_it_says_and_a_refusal_nothing() -> None:
    replies = [bake.Reply(200, False, 400), bake.Reply(429, False, None, "rate_limited"), bake.Reply(200, True, 0), bake.Reply(200, True, 7),
               bake.Reply(400, False, None), bake.Reply(499, False, None)]
    service = Service(replies=iter(replies))
    counts, _ = service.run(seconds=30.0)
    assert counts["microdollars"] == 407 and counts["answered"] == 2 and "no cost told" not in counts
    assert service.lines == [f"not answered: messages short whole a/b status {of}" for of in ("200", "429 rate_limited", "400", "499")]


def test_a_refused_stream_costs_nothing_either() -> None:
    """It is refused before it begins."""
    service = Service(replies=iter([bake.Reply(429, False, None), bake.Reply(200, True, 7)]))
    counts, well = service.run(itertools.repeat(("messages", "a/b", "short", True)), seconds=10.0)
    assert well and counts["microdollars"] == 7 and "no cost told" not in counts


def test_a_sleep_that_ends_early_moves_no_start() -> None:
    service, slept = Service(takes=0.0), []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        service.now += min(seconds, 2.0)

    service.sleep = sleep  # type: ignore[method-assign]
    service.run(seconds=11.0)
    assert service.starts == [0, 5, 10] and slept == [5, 3, 1, 5, 3, 1, 1]


def test_no_answer_so_many_times_in_a_row_ends_it() -> None:
    most, bad = bake.REFUSED_IN_A_ROW, bake.Reply(200, False, 1)
    assert most == 8
    service = Service(replies=iter([bad] * (most - 1) + [bake.Reply(200, True, 1)] + [bad] * most))
    counts, well = service.run(seconds=1000.0)
    assert not well and counts["sent"] == 2 * most and counts["answered"] == 1
    refused = Service(replies=itertools.repeat(bake.Reply(429, False, None)))
    counts, well = refused.run(seconds=1000.0)
    assert not well and counts == {"sent": most, "status 429": most}


def test_it_says_every_hundred_how_it_goes() -> None:
    bad = bake.Reply(200, False, 10)
    service = Service(replies=itertools.chain([bad], itertools.repeat(bake.Reply(200, True, 10), 191), itertools.repeat(bad)))
    _, well = service.run(seconds=5000.0)
    assert not well and [line for line in service.lines if not line.startswith("not answered")] == [
        "100 sent, 99 answered, 0.0010 dollars", "200 sent, 191 answered, 0.0020 dollars"]


KEY = "sk-tr-v1-" + "k" * 20
WHOLE = json.dumps({"type": "message", "stop_reason": "end_turn", "usage": COST}).encode()


def answer(body: bytes = WHOLE, status: int = 200, *headers: str, length: bool = True) -> bytes:
    """A reply as it comes over the wire."""
    named = [f"HTTP/1.1 {status} So", *headers, *([f"Content-Length: {len(body)}"] if length else [])]
    return "\r\n".join([*named, "", ""]).encode() + body


def chunks(*of: bytes) -> list[bytes]:
    return [answer(b"", 200, "Transfer-Encoding: chunked", length=False), *(b"%x\r\n%s\r\n" % (len(part), part) for part in of), b"0\r\n", b"\r\n"]


def slowly(seconds: float, parts: list[bytes]) -> list[Any]:
    """Each of them after so many seconds."""
    return [piece for part in parts for piece in (seconds, part)]


class Wire(io.RawIOBase):
    """In the place of a connection's socket: one that goes nowhere. `takes` says how
    many seconds it takes to try one of its addresses ("connect"), for TLS ("tls")
    and to send the request ("send"), in however many pieces that goes. A number
    among the parts of the reply is the time until the next one comes. The first of
    the addresses refuse. The alarm goes off once its time has come, whatever is
    going on, as the system's does, and `at` is where that was."""

    def __init__(self, *parts: Any, addresses: int = 1, refuse: int = 0, **takes: float) -> None:
        self.parts, self.takes, self.now, self.at = list(parts), takes, 50.0, ""
        self.addresses, self.refuse = [(f"192.0.2.{n + 1}", 443) for n in range(addresses)], refuse
        self.due: float | None = None
        self.alarms: list[float] = []
        self.sent = b""
        self.names: list[Any] = []
        self.opened: list[Any] = []
        self.left = 0

    def setitimer(self, which: int, seconds: float) -> None:
        assert which == signal.ITIMER_REAL
        self.alarms.append(seconds)
        self.due = self.now + seconds if seconds else None

    def step(self, at: str, seconds: float) -> None:
        self.now += seconds
        if self.due is not None and self.now >= self.due:
            self.now, self.due, self.at = self.due, None, at
            signal.raise_signal(signal.SIGALRM)
            raise AssertionError("the alarm ended nothing")

    def connect(self, address: Any) -> None:
        self.opened.append(address)
        self.step("connect", self.takes.get("connect", 0.0))
        if len(self.opened) <= self.refuse:
            raise ConnectionRefusedError(KEY)

    def tls(self, name: str) -> None:
        self.names.append(name)
        self.step("tls", self.takes.get("tls", 0.0))

    def sendall(self, data: bytes) -> None:
        self.step("send", 0.0 if self.sent else self.takes.get("send", 0.0))
        self.sent += data

    def makefile(self, mode: str) -> io.BufferedReader:
        assert mode == "rb"
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while self.parts and isinstance(self.parts[0], float):
            self.step("read", self.parts.pop(0))
        part = self.parts.pop(0) if self.parts else b""
        if isinstance(part, Exception):
            raise part
        if len(part) > len(buffer):
            self.parts.insert(0, part[len(buffer):])
        part = part[: len(buffer)]
        buffer[: len(part)] = part
        return len(part)

    def close(self) -> None:  # http.client lets go of the socket before it has read the reply
        self.left += 1

    def asked(self) -> tuple[str, dict[str, str], Any]:
        head, body = self.sent.split(b"\r\n\r\n", 1)
        first, *headers = head.decode().split("\r\n")
        named = dict(line.split(": ", 1) for line in headers)
        assert named.pop("Content-Length") == str(len(body))
        return first, named, json.loads(body)


class Plain:
    """A Wire's socket before TLS. It can't send, so nothing goes in the clear."""

    def __init__(self, wire: Wire) -> None:
        self.wire, self.timeout = wire, None

    def settimeout(self, seconds: Any) -> None:
        self.timeout = seconds

    def connect(self, address: Any) -> None:
        assert self.timeout == 120
        self.wire.connect(address)

    def setsockopt(self, *of: Any) -> None:
        pass

    close = setsockopt


def lay(monkeypatch: pytest.MonkeyPatch, following: Callable[[], Wire]) -> None:
    """Puts a Wire under each connection. All above it is the real code: http.client,
    socket.create_connection, which tries one address after another, and TLS's settings."""
    of: list[Wire] = []

    def getaddrinfo(host: str, port: int, *more: Any) -> list[Any]:
        assert (host, port) == ("api.trustedrouter.com", 443)
        of.append(following())
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address) for address in of[-1].addresses]

    def wrap_socket(context: ssl.SSLContext, sock: Any, *, server_hostname: str) -> Wire:
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        sock.wire.tls(server_hostname)
        return of[-1]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "socket", lambda *family: Plain(of[-1]))
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)


# A request with every member that a Claude-style one of these has.
REQUEST = {"model": "a/b", "max_tokens": 400, "stream": False, "system": [{"type": "text", "text": "Be brief."}],
           "messages": [{"role": "user", "content": "Oslo? \u2028 \u00fc"}, {"role": "assistant", "content": "Snow."}], "tools": [{"name": "weather", "input_schema": SCHEMA}]}


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Callable[..., Any]]:
    """Sends over a Wire, and says nothing of it."""
    before = signal.getsignal(signal.SIGALRM)

    def over(wire: Wire, route: str = "messages", stream: bool = False, body: Any = REQUEST) -> Any:
        lay(monkeypatch, lambda: wire)
        monkeypatch.setattr(signal, "setitimer", wire.setitimer)
        reply = bake.sender(KEY)(route, stream, copy.deepcopy(body))
        assert wire.alarms == [120, 0] and wire.left >= (wire.sent != b"")
        return reply

    yield over
    signal.signal(signal.SIGALRM, before)
    said = capsys.readouterr()
    assert (said.out, said.err) == ("", "")


@pytest.mark.parametrize(("route", "path"), [("chat", "/v1/chat/completions"), ("responses", "/v1/responses"), ("messages", "/v1/messages")])
def test_a_request_goes_to_our_gateway_with_the_key(send: Callable[..., Any], route: str, path: str) -> None:
    wire = Wire(answer())
    assert send(wire, route) == bake.Reply(200, route == "messages", 12)
    assert wire.names == ["api.trustedrouter.com"] and wire.opened == [("192.0.2.1", 443)]
    first, headers, body = wire.asked()
    assert (first, body) == (f"POST {path} HTTP/1.1", REQUEST)
    assert headers == {"Host": "api.trustedrouter.com", "Accept-Encoding": "identity",
                       "Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
                       "anthropic-version": "2023-06-01", "X-Title": "TrustedRouter bake traffic"}


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("route", ["chat", "responses", "messages"])
def test_every_kind_is_sent_as_it_was_made(send: Callable[..., Any], route: str, stream: bool) -> None:
    """What the gateway gets: the members of each route and whether it is to stream."""
    of = {"chat": {"max_tokens", "messages"}, "responses": {"max_output_tokens", "input"}, "messages": {"max_tokens", "messages"}}[route]
    for shape in bake.SHAPES:
        if shape != "picture_result" or route == "messages":
            made = bake.body(route, "a/b", shape, stream, 3)
            wire = Wire(answer(ENDS[route].encode() if stream else b"{}"))
            assert send(wire, route, stream, made).whole is stream
            sent = wire.asked()[2]
            assert sent == made and {"model", "stream", *of} <= set(sent) and sent["stream"] is stream
            assert ("stream_options" in sent) is (route == "chat" and stream)


@pytest.mark.parametrize("route", ["chat", "responses", "messages"])
def test_a_stream_is_read_to_its_end(send: Callable[..., Any], route: str) -> None:
    raw = ENDS[route].encode()
    wire = Wire(*slowly(10.0, chunks(b": still here\n\n", raw[:33], raw[33:])))
    assert send(wire, route, stream=True) == bake.Reply(200, True, 12) and wire.now == 50 + 60
    # Without its last piece it is none, and one that ends with its connection is read the same way.
    assert not send(Wire(*chunks(raw[:33])), route, stream=True).whole
    assert send(Wire(answer(raw, 200, "Connection: close", length=False)), route, stream=True) == bake.Reply(200, True, 12)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_not_followed(send: Callable[..., Any], status: int) -> None:
    wire = Wire(answer(b"", status, "Location: https://elsewhere.example/v1/messages"))
    assert send(wire) == bake.Reply(status, False, None) and wire.sent.count(b"POST") == len(wire.opened) == 1


@pytest.mark.parametrize(("said", "wait"), [
    ("60", 60), ("1", 1), ("0", 0), ("9999999", 9_999_999), ("12345678", 0), ("", 0), ("-1", 0), ("1.5", 0), ("60 seconds", 0),
    ("Wed, 21 Oct 2026 07:28:00 GMT", 0),
])
@pytest.mark.parametrize("status", [429, 503])
def test_how_long_the_gateway_asks_to_wait(send: Callable[..., Any], status: int, said: str, wait: int) -> None:
    refusal = b'{"error": {"type": "rate_limited"}}'
    assert send(Wire(answer(refusal, status, f"Retry-After: {said}"))) == bake.Reply(status, False, None, "rate_limited", wait)
    # What follows the headers can be lost, and they have said it.
    assert send(Wire(answer(b"", status, f"Retry-After: {said}", "Content-Length: 9", length=False), ConnectionResetError())).wait == wait
    assert send(Wire(answer(refusal, status))) == bake.Reply(status, False, None, "rate_limited", 0)
    assert send(Wire(answer(ENDS["messages"].encode(), 200, f"Retry-After: {said}")), stream=True) == bake.Reply(200, True, 12, "", wait)


def test_one_too_deep_to_read_keeps_what_was_said_of_the_cost(send: Callable[..., Any]) -> None:
    deep = "[" * 200_000
    assert send(Wire(answer((stream(DELTA, done=False) + f"data: {deep}\n\n").encode())), stream=True) == bake.Reply(200, False, 12)
    assert send(Wire(answer(deep.encode(), 400))) == bake.Reply(400, False, None)


@pytest.mark.parametrize("failed", [b"", TimeoutError(KEY), ConnectionResetError()])
def test_a_broken_connection_keeps_what_was_said_of_the_cost(send: Callable[..., Any], failed: Any) -> None:
    said = stream(DELTA, done=False).encode()
    wire = Wire(*chunks(said[:40], said[40:])[:-2], failed)
    assert send(wire, stream=True) == bake.Reply(200, False, 12)


@pytest.mark.parametrize("step", ["connect", "tls", "sendall", "readinto"])
def test_no_reply_at_all(send: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    wire = Wire(answer())

    def fail(*of: Any) -> None:
        raise ConnectionRefusedError(KEY)

    monkeypatch.setattr(wire, step, fail)
    assert send(wire) == bake.Reply(0, False, None)


def test_a_connection_that_cannot_be_made_is_no_reply(send: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*of: Any, **more: Any) -> None:
        raise OSError(KEY)

    monkeypatch.setattr(http.client.HTTPSConnection, "__init__", fail)
    assert send(Wire()) == bake.Reply(0, False, None)


SAID = stream(DELTA, done=False).encode()


@pytest.mark.parametrize(("takes", "parts", "reply", "at"), [
    ({"connect": 121.0}, [answer()], (0, None), "connect"),
    ({"connect": 60.0, "tls": 60.0}, [answer()], (0, None), "tls"),
    ({"connect": 40.0, "tls": 40.0, "send": 40.0}, [answer()], (0, None), "send"),
    ({"connect": 30.0, "tls": 30.0, "send": 30.0}, [30.0, answer()], (0, None), "read"),
    # In the reply's head, in a chunk's size, in a chunk and in what follows the last
    # one: what each call of http.client reads to its end.
    ({}, [b"HTTP/1.1 200 So\r\nX-One: 1\r\n", 120.0], (0, None), "read"),
    ({}, [*chunks()[:1], b"50", 120.0], (200, None), "read"),
    ({}, [*chunks(SAID)[:2], b"50\r\n: still", 120.0], (200, 12), "read"),
    ({}, [*chunks(SAID)[:3], b"X-One: 1\r\n", 120.0], (200, 12), "read"),
])
def test_an_alarm_ends_a_request_wherever_it_is(
    send: Callable[..., Any], takes: dict[str, float], parts: list[Any], reply: tuple[int, int | None], at: str
) -> None:
    wire = Wire(*parts, b"more", **takes)
    assert send(wire, stream=True) == bake.Reply(reply[0], False, reply[1])
    assert wire.now == 50 + 120 and wire.at == at
    assert wire.parts == ([*parts, b"more"] if at != "read" else [answer(), b"more"] if takes else [b"more"])


def test_an_alarm_ends_a_reply_that_goes_on_and_on(send: Callable[..., Any]) -> None:
    """Each piece comes in good time, and the answer never ends."""
    wire = Wire(*chunks(SAID)[:2], *slowly(1.0, chunks(*[b": still here\n\n"] * 500)[1:]))
    assert send(wire, stream=True) == bake.Reply(200, False, 12)
    assert (wire.now, wire.at) == (50 + 120, "read") and wire.parts


def test_an_alarm_leads_to_no_other_address(send: Callable[..., Any]) -> None:
    """As an address that fails does: what connects takes an OSError for that."""
    late = Wire(answer(), connect=121.0, addresses=2)
    assert send(late) == bake.Reply(0, False, None)
    assert late.opened == late.addresses[:1] and late.sent == b"" and late.now == 50 + 120
    next_one = Wire(answer(), connect=60.0, addresses=3, refuse=1)
    assert send(next_one) == bake.Reply(0, False, None) and next_one.opened == next_one.addresses[:2] and next_one.now == 50 + 120
    fine = Wire(answer(), connect=10.0, tls=10.0, send=10.0, addresses=3, refuse=2)
    assert send(fine) == bake.Reply(200, True, 12) and fine.opened == fine.addresses


class Main:
    """main() with a catalog of its own and run() held back."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str = KEY + "\n", well: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self.file = tmp_path / "key"
        self.file.write_text(key)
        rows = {name: model(name) for name in ("a/b", "c/d", "e/f", "g/h")}
        for name, row in rows.items():
            row["architecture"]["output_modalities"] = {"e/f": ["embeddings"], "g/h": ["text", "image"]}.get(name, ["text"])
        rows["trustedrouter/one"] = {**rows["a/b"], "id": "trustedrouter/one"}
        rows["i/j"] = {**model("i/j", ("text",), ()), "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
        monkeypatch.setattr(bake, "catalog", lambda: rows)
        monkeypatch.setattr(bake, "sender", lambda key: ("sends with", key))

        def run(turns: Any, send: Any, **of: Any) -> tuple[Counter[str], bool]:
            self.calls.append({"turns": turns, "send": send, **of})
            return Counter(sent=41), well

        monkeypatch.setattr(bake, "run", run)

    def __call__(self, leave_out: str = "", **of: str) -> int:
        of = {"key_file": str(self.file), "routes": "chat,messages", "models": "a/b", "hours": "2", **of}
        result: int = bake.main([f"--{name.replace('_', '-')}={value}" for name, value in of.items() if name != leave_out])
        return result


def test_the_command_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main = Main(monkeypatch, tmp_path)
    assert main(every="3", most_dollars="1.5", seed="7", without="tool,picture", models="c/d,a/b") == 0
    [call] = main.calls
    assert call["send"] == ("sends with", KEY)
    assert (call["every"], call["seconds"], call["most_microdollars"]) == (3.0, 7200.0, 1_500_000)
    assert call["clock"] is time.monotonic and call["sleep"] is time.sleep  # which go on while it waits
    of = bake.kinds(["chat", "messages"], [model("a/b"), model("c/d")], ["picture", "tool"])
    assert list(itertools.islice(call["turns"], 60)) == list(itertools.islice(bake.in_turn(of, 7), 60))
    said = capsys.readouterr()
    assert f"{len(of)} kinds of request, one every 3 seconds" in said.out and KEY not in said.out + said.err
    assert said.out.splitlines()[-1].endswith('Z {"sent": 41}')
    # Every route, and of each model what its catalog entry takes.
    assert main(routes="responses,chat,messages", models="i/j,a/b") == 0
    of = bake.kinds(["chat", "messages", "responses"], [model("a/b"), model("i/j", ("text",), ())])
    assert list(itertools.islice(main.calls[-1]["turns"], 60)) == list(itertools.islice(bake.in_turn(of, 1), 60))
    assert {route for route, _, _, _ in of} == {"chat", "responses", "messages"}
    assert {shape for _, name, shape, _ in of if name == "i/j"} == {"short", "cut_off", "long", "turns"}
    for dollars, microdollars in (("0.000249", 249), ("0.000001", 1), ("0.29", 290_000)):
        assert main(most_dollars=dollars) == 0 and main.calls[-1]["most_microdollars"] == microdollars
    short = Main(monkeypatch, tmp_path, well=False)
    assert short() == 1 and (short.calls[0]["every"], short.calls[0]["most_microdollars"]) == (5.0, 1_000_000)


def test_a_run_says_neither_the_key_nor_a_word_of_a_reply(
    send: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole script, but for the catalog, the order, the clock and the wire. What
    goes over the wire is each request as the tests above have it."""
    real_sender, real_run = bake.sender, bake.run
    main = Main(monkeypatch, tmp_path)
    wires: list[Wire] = []
    said = json.dumps({"type": "message", "stop_reason": "end_turn", "content": "secret", "usage": COST}).encode()
    replies: Iterator[Any] = itertools.cycle([
        [answer(said)],
        [answer(b'{"type": "message", "content": "sec', 200, "Transfer-Encoding: chunked", length=False), ConnectionResetError("secret" + KEY)],
        [answer(b'{"error": {"type": "server_error", "message": "secret"}}', 500)],
        [answer(b'{"error": {"type": "Secret words", "message": "secret"}}', 429)],
    ])

    def following() -> Wire:
        wires.append(Wire(*next(replies)))
        return wires[-1]

    now = itertools.count(0.0, 0.5)
    lay(monkeypatch, following)
    monkeypatch.setattr(signal, "setitimer", lambda which, seconds: None)
    monkeypatch.setattr(bake, "in_turn", lambda of, seed: itertools.cycle([("messages", "a/b", "short", False), ("messages", "c/d", "short", False)]))
    monkeypatch.setattr(bake, "sender", real_sender)
    monkeypatch.setattr(bake, "run", lambda turns, send, **of: real_run(turns, send, **{**of, "clock": lambda: next(now), "sleep": lambda seconds: None}))
    assert main(routes="messages", models="a/b,c/d") == 1
    # Of each four, two don't say what they cost, so the fifth of those is the tenth of all.
    things = ("tree", "river", "metal", "bird", "city", "spice", "planet", "tool", "fish", "stone")
    assert [wire.asked()[2] for wire in wires] == [
        {"model": name, "max_tokens": 400, "stream": False, "messages": [{"role": "user", "content": f"Name one {thing}, and nothing else."}]}
        for name, thing in zip(["a/b", "c/d"] * 5, things, strict=True)]
    shown = capsys.readouterr()
    assert "secret" not in (shown.out + shown.err).lower() and KEY not in shown.out + shown.err
    assert shown.out.count("status 500 server_error") == 2 and shown.out.count("status 429\n") == 2
    assert json.loads(shown.out.splitlines()[-1].split(" ", 1)[1]) == {
        "answered": 3, "answered messages short whole": 3, "microdollars": 36, "no cost told": 5, "sent": 10,
        "status 200": 6, "status 429": 2, "status 500": 2}


@pytest.mark.parametrize(("reply", "sent", "code"), [(answer(), 3, 0), (answer(b"{}", 429), 8, 1)])
def test_the_script_ends_with_what_came_of_it(
    reply: bytes, sent: int, code: int, send: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """As a shell runs it, with nothing of its own replaced: a run that went wrong says so."""
    wires: list[Wire] = []
    now = [0.0]

    def following() -> Wire:
        wires.append(Wire(reply))
        return wires[-1]

    lay(monkeypatch, following)
    monkeypatch.setattr(signal, "setitimer", lambda which, seconds: None)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    row = {**model("a/b"), "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout: io.BytesIO(json.dumps({"data": [row]}).encode()))
    key = tmp_path / "key"
    key.write_text(KEY)
    hours = "0.75" if code == 0 else "9"
    without = ",".join(shape for shape in bake.SHAPES if shape != "short")
    monkeypatch.setattr(sys, "argv", [str(_PATH), "--key-file", str(key), "--routes", "messages", "--models", "a/b", "--without", without,
                                      "--hours", hours, "--every", "900"])
    with pytest.raises(SystemExit) as ended:
        runpy.run_path(str(_PATH), run_name="__main__")
    assert ended.value.code == code and len(wires) == sent
    assert f'"sent": {sent}' in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.parametrize("wrong", [
    {"hours": "0"}, {"hours": "-1"}, {"hours": "inf"}, {"hours": "nan"}, {"every": "0"}, {"every": "-5"}, {"most_dollars": "nan"},
    {"most_dollars": "0.0000001"}, {"most_dollars": "1000001"}, {"most_dollars": "1e308"}, {"hours": "1e308"}, {"models": "a/b,g/h"},
    {"models": "a/b,trustedrouter/one"}, {"most_dollars": "0"}, {"routes": "batch"}, {"routes": ""}, {"without": "pictures"}, {"models": "no/such"}, {"models": "a/b,e/f"}, {"models": ""},
])
def test_a_wrong_command_line_sends_nothing(
    wrong: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = Main(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as ended:
        main(**wrong)
    assert ended.value.code == 2 and main.calls == [] and KEY not in capsys.readouterr().err


@pytest.mark.parametrize("name", ["key_file", "routes", "models", "hours"])
def test_what_decides_the_run_has_no_default(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Not even the catalog is asked for when one is missing."""
    main, asked = Main(monkeypatch, tmp_path), []
    monkeypatch.setattr(bake, "catalog", lambda: asked.append(1))
    with pytest.raises(SystemExit) as ended:
        main(leave_out=name)
    assert ended.value.code == 2 and main.calls == [] and asked == []
    assert capsys.readouterr().err.splitlines()[-1].endswith(f"the following arguments are required: --{name.replace('_', '-')}")


@pytest.mark.parametrize("key", [KEY + "\nX-Other: 1", KEY + " " + KEY, "", KEY[:7], KEY * 20, "sk-\u00fc" + KEY])
def test_a_key_file_that_holds_anything_else(key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main = Main(monkeypatch, tmp_path, key=key)
    with pytest.raises(SystemExit):
        main()
    said = capsys.readouterr()
    assert main.calls == [] and (not key or key[:7] not in said.out + said.err)


def test_the_catalog_is_asked_without_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def urlopen(request: Any, timeout: float) -> io.BytesIO:
        asked.append(request)
        assert timeout == 60
        return io.BytesIO(b'{"data": [{"id": "a/b"}]}')

    monkeypatch.setattr(bake.urllib.request, "urlopen", urlopen)
    assert bake.catalog() == {"a/b": {"id": "a/b"}}
    [request] = asked
    assert request.full_url == "https://trustedrouter.com/v1/models?view=compact" and dict(request.header_items()) == {"User-agent": "trustedrouter-bake-traffic"}
    assert KEY not in repr(request.header_items())
