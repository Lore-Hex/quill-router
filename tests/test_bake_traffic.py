"""scripts/fastpath/bake_traffic.py: what it sends, and when it stops."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import itertools
import json
import struct
import sys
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
    return {"id": name, "architecture": {"input_modalities": list(modalities)}, "supported_parameters": list(parameters)}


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
    inside = bake.body("messages", "a/b", "picture_result", False, 0)["messages"][-1]["content"]
    assert inside == [{"type": "tool_result", "tool_use_id": "call_0", "content": [{"type": "image", "source": source}]}]

    assert bake.body("chat", "a/b", "turns", False, 0)["messages"][0] == {"role": "system", "content": "Be brief."}
    answers = bake.body("responses", "a/b", "turns", False, 0)
    assert answers["instructions"] == "Be brief." and answers["input"][1] == {"role": "assistant", "content": "Done."}
    assert bake.body("messages", "a/b", "turns", False, 0)["system"] == [
        {"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}]


def test_only_what_a_model_takes_is_asked_of_it() -> None:
    everything = {(shape, stream) for shape in bake.SHAPES for stream in (False, True)}
    asked = bake.kinds(["messages"], [model("a/all")])
    assert {(shape, stream) for _, _, shape, stream in asked} == everything and len(asked) == len(everything)
    assert {shape for _, _, shape, _ in bake.kinds(["chat", "responses"], [model("a/all")])} == set(bake.SHAPES) - {"picture_result"}
    assert {shape for _, _, shape, _ in bake.kinds(["messages"], [model("a/text", ("text",))])} == {
        "short", "cut_off", "long", "turns", "tool", "tool_result"}
    assert {shape for _, _, shape, _ in bake.kinds(["messages"], [model("a/no-tools", parameters=())])} == {
        "short", "cut_off", "long", "turns", "picture"}
    assert {shape for _, _, shape, _ in bake.kinds(["messages"], [model("a/all")], ["picture", "tool"])} == {
        "short", "cut_off", "long", "turns", "tool_result", "picture_result"}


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
    assert ask("cut_off")["max_tokens"] == 24 and "page" in ask("cut_off")["messages"][0]["content"]
    assert {ask(shape)["max_tokens"] for shape in bake.SHAPES if shape != "cut_off"} == {400}
    assert ask("tool")["tools"] and len(ask("tool")["messages"]) == 1
    assert [message["role"] for message in ask("turns")["messages"]] == ["user", "assistant", "user"]


@pytest.mark.parametrize("route", ["chat", "responses", "messages"])
def test_a_stream_is_asked_for_or_not(route: str) -> None:
    streamed, whole = (bake.body(route, "a/b", "short", stream, 0) for stream in (True, False))
    assert streamed.pop("stream") is True and whole.pop("stream") is False
    assert streamed.pop("stream_options", None) == ({"include_usage": True} if route == "chat" else None)
    assert streamed == whole


def test_every_kind_has_its_turn() -> None:
    of = bake.kinds(["chat", "responses", "messages"], [model("a/b"), model("c/d", ("text",))])
    assert {(route, name) for route, name, _, _ in of} == set(itertools.product(("chat", "responses", "messages"), ("a/b", "c/d")))
    turns = list(itertools.islice(bake.in_turn(of, 3), 2 * len(of)))
    first, second = turns[: len(of)], turns[len(of):]
    assert Counter(first) == Counter(second) == dict.fromkeys(of, 1) and first != second
    assert turns == list(itertools.islice(bake.in_turn(of, 3), 2 * len(of)))
    assert turns != list(itertools.islice(bake.in_turn(of, 4), 2 * len(of)))


COST = {"total_cost_microdollars": 12}
CUT_OFF = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}


def stream(*events: Any, done: bool = True) -> str:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + ("data: [DONE]\n\n" if done else "")


CHAT = ({"choices": [{"delta": {"content": "Oak"}, "finish_reason": None}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]})
DELTA = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": COST}


@pytest.mark.parametrize(("route", "text"), [
    ("chat", stream(*CHAT, {"choices": [], "usage": {"total_cost_microdollars": 3}}, {"choices": [], "usage": COST})),
    ("responses", stream({"type": "trusted_router.settlement", "usage": COST}, {"type": "response.completed", "response": {"status": "completed"}}, done=False)),
    ("responses", stream({"type": "response.incomplete", "response": {**CUT_OFF, "usage": COST}}, done=False)),
    ("messages", "event: message_delta\n" + stream(DELTA, {"type": "message_stop"}, done=False)),
])
def test_a_whole_stream(route: str, text: str) -> None:
    assert bake.read(route, True, 200, text) == bake.Reply(200, True, 12)
    if route == "responses":  # which says [DONE] after its last event
        assert bake.read(route, True, 200, text + "data: [DONE]\n\n") == bake.Reply(200, True, 12)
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


def test_a_reply_that_names_no_end_is_not_whole() -> None:
    for route, reply in (("chat", {"choices": [{"finish_reason": None}]}), ("chat", {"choices": [{"finish_reason": "error"}]}),
                         ("chat", {"choices": ["stop"]}), ("messages", {"type": "message", "stop_reason": None}),
                         ("responses", {"status": "in_progress"}), ("responses", {"status": "incomplete", "incomplete_details": None})):
        assert bake.read(route, False, 200, json.dumps({**reply, "usage": COST})) == bake.Reply(200, False, 12)


@pytest.mark.parametrize(("route", "text"), [
    ("chat", stream({"choices": [], "usage": COST}, {"error": {"message": "upstream"}})),
    ("chat", stream(*CHAT, {"choices": [], "usage": COST, "error": {"message": "late"}})),
    ("chat", stream({"choices": [], "usage": COST})),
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
    ('{"error": {"type": "Bearer sk-secret"}}', ""), ('{"error": {"type": 7}}', ""), ('{"error": "secret"}', ""), ("<html>secret", ""), ("", ""),
])
def test_a_refusal_is_known_by_its_type_alone(text: str, error: str) -> None:
    assert bake.read("chat", True, 429, text) == bake.Reply(429, False, None, error)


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
    assert counts["answered chat tool streamed"] == counts["answered responses cut_off streamed"] == 1


def test_the_time_ends_a_wait_too() -> None:
    service = Service()
    service.run(every=3600.0, seconds=6.0)
    assert service.starts == [0] and service.now == 106


def test_two_never_start_closer_than_every() -> None:
    service = Service(takes=[9.99, 0.1, 12.0, 0.1, 0.1])
    service.run(seconds=32.0)
    assert service.starts == [0, 9.99, 14.99, 26.99, 31.99]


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
    replies = [bake.Reply(200, False, 400), bake.Reply(429, False, None, "rate_limited"), bake.Reply(200, True, 0), bake.Reply(200, True, 7)]
    service = Service(replies=iter(replies))
    counts, _ = service.run()
    assert counts["microdollars"] == 407 and counts["answered"] == 2 and "no cost told" not in counts
    assert service.lines == ["not answered: messages short whole a/b status 200", "not answered: messages short whole a/b status 429 rate_limited"]


def test_no_answer_so_many_times_in_a_row_ends_it() -> None:
    most, bad = bake.REFUSED_IN_A_ROW, bake.Reply(200, False, 1)
    assert most == 8
    service = Service(replies=iter([bad] * (most - 1) + [bake.Reply(200, True, 1)] + [bad] * most))
    counts, well = service.run(seconds=1000.0)
    assert not well and counts["sent"] == 2 * most and counts["answered"] == 1


def test_it_says_every_hundred_how_it_goes() -> None:
    bad = bake.Reply(200, False, 10)
    service = Service(replies=itertools.chain([bad], itertools.repeat(bake.Reply(200, True, 10), 191), itertools.repeat(bad)))
    _, well = service.run(seconds=5000.0)
    assert not well and [line for line in service.lines if not line.startswith("not answered")] == [
        "100 sent, 99 answered, 0.0010 dollars", "200 sent, 191 answered, 0.0020 dollars"]


KEY = "sk-tr-v1-" + "k" * 20
WHOLE = json.dumps({"type": "message", "stop_reason": "end_turn", "usage": COST}).encode()


class Wire:
    """In the place of http.client's connection, one that goes nowhere. Each of
    its steps takes `takes` seconds, or as long as it may wait if that is less."""

    def __init__(self, status: int = 200, parts: Any = (WHOLE, b""), takes: float = 0.0, headers: dict[str, str] | None = None) -> None:
        self.status, self.parts, self.takes, self.now = status, iter(parts), takes, 50.0
        self.headers = headers or {}
        self.waits: list[float] = []
        self.opened: list[Any] = []
        self.sent: list[Any] = []
        self.closed = 0
        self.sock: Any = None

    def __call__(self, host: str, *, timeout: float) -> Wire:
        self.opened.append(host)
        self.waits.append(timeout)
        return self

    def settimeout(self, seconds: float) -> None:
        self.waits.append(seconds)

    def step(self) -> None:
        self.now += min(self.takes, self.waits[-1])
        if self.takes > self.waits[-1]:
            raise TimeoutError(KEY)

    def connect(self) -> None:
        self.step()
        self.sock = self

    def request(self, *of: Any) -> None:
        self.step()
        self.sent.append(of)

    def getresponse(self) -> Wire:
        self.step()
        self.sock = None  # as http.client does for a reply that ends with the connection
        return self

    def getheader(self, name: str, default: Any = None) -> Any:
        return self.headers.get(name, default)

    def read1(self, most: int) -> bytes:
        self.step()
        part = next(self.parts)
        if isinstance(part, Exception):
            raise part
        assert len(part) <= most
        return bytes(part)

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Callable[..., Any]]:
    """Sends over a Wire, which only TLS leads to, and says nothing of it."""

    def plain(*of: Any, **more: Any) -> None:
        raise AssertionError("the key would go in the clear")

    monkeypatch.setattr(http.client, "HTTPConnection", plain)

    def over(wire: Wire, route: str = "messages", stream: bool = False) -> Any:
        monkeypatch.setattr(http.client, "HTTPSConnection", wire)
        return bake.sender(KEY, clock=lambda: wire.now)(route, stream, {"model": "a/b"})

    yield over
    said = capsys.readouterr()
    assert (said.out, said.err) == ("", "")


@pytest.mark.parametrize(("route", "path"), [("chat", "/v1/chat/completions"), ("responses", "/v1/responses"), ("messages", "/v1/messages")])
def test_a_request_goes_to_our_gateway_with_the_key(send: Callable[..., Any], route: str, path: str) -> None:
    wire = Wire()
    assert send(wire, route) == bake.Reply(200, route == "messages", 12)
    assert wire.opened == ["api.trustedrouter.com"] and wire.closed == 1
    [(method, asked, body, headers)] = wire.sent
    assert (method, asked, json.loads(body)) == ("POST", path, {"model": "a/b"})
    assert headers == {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
                       "anthropic-version": "2023-06-01", "X-Title": "TrustedRouter bake traffic"}


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_not_followed(send: Callable[..., Any], status: int) -> None:
    wire = Wire(status, (b"",), headers={"Location": "https://elsewhere.example/v1/messages"})
    assert send(wire) == bake.Reply(status, False, None) and len(wire.sent) == len(wire.opened) == 1


@pytest.mark.parametrize("failed", [http.client.IncompleteRead(b""), TimeoutError(KEY), ConnectionResetError()])
def test_a_broken_connection_keeps_what_was_said_of_the_cost(send: Callable[..., Any], failed: Exception) -> None:
    said = stream(DELTA, done=False).encode()
    wire = Wire(parts=(said[:40], said[40:], failed))
    assert send(wire, stream=True) == bake.Reply(200, False, 12) and wire.closed == 1


@pytest.mark.parametrize("step", ["connect", "request", "getresponse"])
def test_no_reply_at_all(send: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    wire = Wire()

    def fail(*of: Any) -> None:
        raise ConnectionRefusedError(KEY)

    monkeypatch.setattr(wire, step, fail)
    assert send(wire) == bake.Reply(0, False, None) and wire.closed == 1


@pytest.mark.parametrize(("takes", "waits"), [
    (7.0, [120, 113, 106, 99, 92, 85, 78, 71, 64, 57, 50, 43, 36, 29, 22, 15, 8, 1]),
    (50.0, [120, 70, 20]), (119.0, [120, 1]), (121.0, [120]), (40.0, [120, 80, 40]),
])
def test_every_wait_is_cut_to_what_is_left(send: Callable[..., Any], takes: float, waits: list[float]) -> None:
    wire = Wire(parts=itertools.repeat(b": still here\n\n"), takes=takes)
    assert not send(wire, stream=True).whole
    assert wire.waits == waits and wire.now == 50 + 120 and wire.closed == 1


class Main:
    """main() with a catalog of its own and run() held back."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str = KEY + "\n", well: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self.file = tmp_path / "key"
        self.file.write_text(key)
        rows = {name: model(name) for name in ("a/b", "c/d", "e/f")}
        for name, row in rows.items():
            row["architecture"]["output_modalities"] = ["embeddings"] if name == "e/f" else ["text"]
        monkeypatch.setattr(bake, "catalog", lambda: rows)
        monkeypatch.setattr(bake, "sender", lambda key: ("sends with", key))

        def run(turns: Any, send: Any, **of: Any) -> tuple[Counter[str], bool]:
            self.calls.append({"turns": turns, "send": send, **of})
            return Counter(sent=41), well

        monkeypatch.setattr(bake, "run", run)

    def __call__(self, **of: str) -> int:
        of = {"routes": "chat,messages", "models": "a/b", "hours": "2", **of}
        result: int = bake.main(["--key-file", str(self.file), *(x for name, value in of.items() for x in (f"--{name.replace('_', '-')}={value}",))])
        return result


def test_the_command_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main = Main(monkeypatch, tmp_path)
    assert main(every="3", most_dollars="1.5", seed="7", without="picture", models="c/d,a/b") == 0
    [call] = main.calls
    assert call["send"] == ("sends with", KEY)
    assert (call["every"], call["seconds"], call["most_microdollars"]) == (3.0, 7200.0, 1_500_000)
    of = bake.kinds(["chat", "messages"], [model("a/b"), model("c/d")], ["picture"])
    assert list(itertools.islice(call["turns"], 60)) == list(itertools.islice(bake.in_turn(of, 7), 60))
    said = capsys.readouterr()
    assert f"{len(of)} kinds of request, one every 3 seconds" in said.out and KEY not in said.out + said.err
    assert said.out.splitlines()[-1].endswith('Z {"sent": 41}')
    assert Main(monkeypatch, tmp_path, well=False)() == 1


def test_a_run_says_neither_the_key_nor_a_word_of_a_reply(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The whole script, but for the catalog, the clock and the wire."""
    real_sender, real_run = bake.sender, bake.run
    main = Main(monkeypatch, tmp_path)
    wires: list[Wire] = []
    replies: Iterator[Any] = itertools.cycle([
        (200, [json.dumps({"type": "message", "stop_reason": "end_turn", "content": "secret", "usage": COST}).encode(), b""]),
        (200, [b'{"type": "message", "content": "sec', ConnectionResetError("secret" + KEY)]),
        (500, [b'{"error": {"type": "server_error", "message": "secret"}}', b""]),
        (429, [b'{"error": {"type": "Secret words", "message": "secret"}}', b""]),
    ])

    def connect(host: str, *, timeout: float) -> Wire:
        wires.append(Wire(*next(replies)))
        return wires[-1](host, timeout=timeout)

    now = itertools.count(0.0, 0.5)
    monkeypatch.setattr(http.client, "HTTPSConnection", connect)
    monkeypatch.setattr(bake, "sender", lambda key: real_sender(key, clock=lambda: 0.0))
    monkeypatch.setattr(bake, "run", lambda turns, send, **of: real_run(turns, send, **{**of, "clock": lambda: next(now), "sleep": lambda seconds: None}))
    assert main(routes="messages", models="a/b,c/d") == 1
    assert [json.loads(wire.sent[0][2])["model"] for wire in wires].count("c/d") in range(1, len(wires))
    said = capsys.readouterr()
    assert "secret" not in (said.out + said.err).lower() and KEY not in said.out + said.err
    assert "status 500 server_error" in said.out and '"no cost told": 5' in said.out.splitlines()[-1]


@pytest.mark.parametrize("wrong", [
    {"hours": "0"}, {"hours": "-1"}, {"hours": "inf"}, {"hours": "nan"}, {"every": "0"}, {"every": "-5"}, {"most_dollars": "nan"},
    {"most_dollars": "0"}, {"routes": "batch"}, {"routes": ""}, {"without": "pictures"}, {"models": "no/such"}, {"models": "a/b,e/f"}, {"models": ""},
])
def test_a_wrong_command_line_sends_nothing(
    wrong: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = Main(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as ended:
        main(**wrong)
    assert ended.value.code == 2 and main.calls == [] and KEY not in capsys.readouterr().err


@pytest.mark.parametrize("key", [KEY + "\nX-Other: 1", KEY + " " + KEY, "", "sk-\u00fc" + KEY])
def test_a_key_file_that_holds_anything_else(key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main = Main(monkeypatch, tmp_path, key=key)
    with pytest.raises(SystemExit):
        main()
    assert main.calls == [] and KEY not in capsys.readouterr().err


def test_the_catalog_is_asked_without_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def urlopen(request: Any, timeout: float) -> io.BytesIO:
        asked.append(request)
        return io.BytesIO(b'{"data": [{"id": "a/b"}]}')

    monkeypatch.setattr(bake.urllib.request, "urlopen", urlopen)
    assert bake.catalog() == {"a/b": {"id": "a/b"}}
    [request] = asked
    assert request.full_url == "https://trustedrouter.com/v1/models?view=compact" and not {"authorization", "x-api-key"} & {name.lower() for name, _ in request.header_items()}
    assert KEY not in repr(request.header_items())
