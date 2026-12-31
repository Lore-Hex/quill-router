"""scripts/fastpath/bake_traffic.py: what it sends, and when it stops."""

from __future__ import annotations

import base64
import importlib.util
import itertools
import json
import sys
from collections import Counter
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
SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}


def model(name: str, modalities: tuple[str, ...] = ("text", "image"), parameters: tuple[str, ...] = ("tools",)) -> dict[str, Any]:
    return {"id": name, "architecture": {"input_modalities": list(modalities)}, "supported_parameters": list(parameters)}


def test_a_picture_is_a_png() -> None:
    raw = base64.b64decode(bake.picture())
    assert raw.startswith(b"\x89PNG\r\n\x1a\n") and raw.endswith(b"IEND\xaeB`\x82")


def test_a_tool_result_in_each_form() -> None:
    chat = bake.body("chat", "a/b", "tool_result", True, 7)
    assert chat == {
        "model": "a/b", "max_tokens": 400, "stream": True, "stream_options": {"include_usage": True},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "What is the weather in Oslo?"}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_7", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Oslo"}'}}]},
            {"role": "tool", "tool_call_id": "call_7", "content": "Snow, 2 below zero."},
        ],
        "tools": [{"type": "function", "function": {"name": "weather", "description": "The weather of a city.", "parameters": SCHEMA}}],
    }
    assert bake.body("responses", "a/b", "tool_result", False, 7) == {
        "model": "a/b", "max_output_tokens": 400, "stream": False,
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "What is the weather in Oslo?"}]},
            {"type": "function_call", "call_id": "call_7", "name": "weather", "arguments": '{"city": "Oslo"}'},
            {"type": "function_call_output", "call_id": "call_7", "output": "Snow, 2 below zero."},
        ],
        "tools": [{"type": "function", "name": "weather", "description": "The weather of a city.", "parameters": SCHEMA}],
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
        {"role": "user", "content": [{**asked, "type": "input_text"}, {"type": "input_image", "image_url": URL}]}]
    assert bake.body("messages", "a/b", "picture", False, 0)["messages"] == [
        {"role": "user", "content": [asked, {"type": "image", "source": source}]}]
    inside = bake.body("messages", "a/b", "picture_result", False, 0)["messages"][-1]["content"]
    assert inside == [{"type": "tool_result", "tool_use_id": "call_0", "content": [{"type": "image", "source": source}]}]

    assert bake.body("chat", "a/b", "turns", False, 0)["messages"][0] == {"role": "system", "content": "Be brief."}
    answers = bake.body("responses", "a/b", "turns", False, 0)
    assert answers["instructions"] == "Be brief." and answers["input"][1]["content"] == [{"type": "output_text", "text": "Done."}]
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


def test_every_kind_has_its_turn() -> None:
    of = bake.kinds(["chat", "messages"], [model("a/b"), model("c/d", ("text",))])
    turns = list(itertools.islice(bake.in_turn(of, 3), 2 * len(of)))
    assert Counter(turns) == dict.fromkeys(of, 2)
    assert turns[: len(of)] != turns[len(of):] and turns == list(itertools.islice(bake.in_turn(of, 3), 2 * len(of)))


@pytest.mark.parametrize(("reply", "microdollars"), [
    ('{"usage":{"total_cost_microdollars":12}}', 12),
    ('data: {"usage":{"total_cost_microdollars": 3}}\n\ndata: {"usage":{"total_cost_microdollars": 12}}\n\n', 12),
    ('{"error":{}}', 0),
])
def test_a_reply_says_what_it_cost(reply: str, microdollars: int) -> None:
    assert bake.cost(reply) == microdollars


class Service:
    """A clock, and a service whose answers take `takes` seconds of it."""

    def __init__(self, takes: float = 1.0, statuses: Any = None, cost: int = 10) -> None:
        self.now, self.takes, self.cost, self.starts, self.lines = 100.0, takes, cost, [], []  # type: ignore[var-annotated]
        self.statuses = statuses or itertools.repeat(200)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now += seconds

    def send(self, path: str, body: dict[str, Any]) -> tuple[int, str]:
        assert path == "/v1/messages" and body["model"] == "a/b"
        self.starts.append(self.now - 100)
        self.now += self.takes
        status = next(self.statuses)
        return status, json.dumps({"usage": {"total_cost_microdollars": self.cost}} if status == 200 else {"error": "busy"})

    def run(self, **limits: Any) -> tuple[Counter[str], bool]:
        turns = itertools.cycle([("messages", "a/b", "short", False)])
        return bake.run(turns, self.send, clock=lambda: self.now, sleep=self.sleep, say=self.lines.append,
                        **{"every": 5.0, "seconds": 20.0, "most_microdollars": 10**6, **limits})


def test_one_starts_every_so_often_until_the_time_is_over() -> None:
    service = Service()
    counts, whole = service.run()
    assert service.starts == [0, 5, 10, 15] and whole
    assert counts == {"sent": 4, "status 200": 4, "answered messages short whole": 4, "microdollars": 40}


def test_what_was_missed_is_not_made_up_for() -> None:
    service = Service(takes=12)
    service.run(seconds=40.0)
    assert service.starts == [0, 12, 24, 36]


def test_the_money_ends_it() -> None:
    service = Service(cost=400)
    counts, whole = service.run(most_microdollars=1000)
    assert counts["sent"] == 3 and counts["microdollars"] == 1200 and whole


def test_refusals_in_a_row_end_it() -> None:
    most = bake.REFUSED_IN_A_ROW
    service = Service(statuses=iter([429] * (most - 1) + [200] + [503] * most))
    counts, whole = service.run(seconds=1000.0)
    assert not whole and counts["sent"] == 2 * most and counts["status 200"] == 1
    assert len(service.lines) == 2 * most - 1 and service.lines[-1] == '503 messages a/b short whole: {"error": "busy"}'
