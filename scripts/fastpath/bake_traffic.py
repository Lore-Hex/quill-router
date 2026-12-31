"""Sends small, varied requests of our own, so that a size under count does not
have to wait for customers (docs/runbooks/fastpath-deploy.md, "Traffic of our own").

    bake_traffic.py --key-file FILE --routes messages --models a/b,c/d --hours 4
                    --every 5 --most-dollars 1 [--without picture,picture_result]

The requests go through the public gateway like anyone's, with the key in FILE,
which is never printed. They take turns through every pair of a route and a
model, streamed and not, and the kinds in SHAPES, as far as the model's catalog
entry takes them, in an order that --seed gives. One starts every EVERY seconds,
and one that would start while another is still under way is left out.

It stops when the time is over, or before it when what the replies say they cost
reaches the limit, and with exit code 1 when REFUSED_IN_A_ROW requests in a row
were not answered, since then something is wrong with them or with the service.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import itertools
import json
import random
import re
import struct
import sys
import time
import urllib.request
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

HOST = "api.trustedrouter.com"
CATALOG = "https://trustedrouter.com/v1/models?view=compact"
ROUTES = {"chat": "/v1/chat/completions", "responses": "/v1/responses", "messages": "/v1/messages"}
REFUSED_IN_A_ROW = 8
_THINGS = ("tree", "river", "metal", "bird", "city", "spice", "planet", "tool", "fish", "stone")
_WEATHER = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
_COST = re.compile(r'"total_cost_microdollars":\s*(\d+)')


def picture(side: int = 32) -> str:
    """A plain red PNG, in base64."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + bytes((200, 30, 30)) * side for _ in range(side))
    head = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode()


# A talk is Anthropic's form of it, which holds all that the other two do:
# (system, messages, whether tools are offered, the most tokens of the answer).
Talk = tuple[str, list[dict[str, Any]], bool, int]


def _talk(shape: str, n: int) -> Talk:
    ask = f"Name one {_THINGS[n % len(_THINGS)]}, and nothing else."
    red = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": picture()}}
    called = {"role": "assistant", "content": [{"type": "tool_use", "id": f"call_{n}", "name": "weather", "input": {"city": "Oslo"}}]}

    def result(content: Any) -> dict[str, Any]:
        return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"call_{n}", "content": content}]}

    question = {"role": "user", "content": ask}
    if shape == "short":
        return "", [question], False, 400
    if shape == "cut_off":  # ends at its limit, inside its reasoning or its answer
        return "", [{"role": "user", "content": f"Write a page about one {_THINGS[n % len(_THINGS)]}."}], False, 24
    if shape == "long":  # the same beginning each time, so that part of it is read from a cache
        rule = " ".join(f"Rule {i}: answer in as few words as you can, whatever is asked." for i in range(120))
        return rule, [question], False, 400
    if shape == "turns":
        return "Be brief.", [question, {"role": "assistant", "content": "Done."}, {"role": "user", "content": "And another."}], False, 400
    if shape == "tool":
        return "", [{"role": "user", "content": "What is the weather in Oslo? Use the tool."}], True, 400
    if shape == "tool_result":
        return "", [{"role": "user", "content": "What is the weather in Oslo?"}, called, result("Snow, 2 below zero.")], True, 400
    if shape == "picture":
        return "", [{"role": "user", "content": [{"type": "text", "text": "Which colour is this?"}, red]}], False, 400
    assert shape == "picture_result"
    return "", [{"role": "user", "content": "What does the camera in Oslo show?"}, called, result([red])], True, 400


SHAPES = ("short", "cut_off", "long", "turns", "tool", "tool_result", "picture", "picture_result")


def _blocks(content: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def _url(block: dict[str, Any]) -> str:
    return f"data:{block['source']['media_type']};base64,{block['source']['data']}"


def body(route: str, model: str, shape: str, stream: bool, n: int) -> dict[str, Any]:
    """The request of a shape in the form of its route."""
    system, messages, tools, most = _talk(shape, n)
    if route == "messages":
        out: dict[str, Any] = {"model": model, "max_tokens": most, "stream": stream, "messages": messages}
        if system:
            out["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if tools:
            out["tools"] = [{"name": "weather", "description": "The weather of a city.", "input_schema": _WEATHER}]
        return out
    items: list[dict[str, Any]] = []
    chat = route == "chat"
    for message in messages:
        parts: list[dict[str, Any]] = []
        for block in _blocks(message["content"]):
            if block["type"] == "text":
                kind = "text" if chat else "output_text" if message["role"] == "assistant" else "input_text"
                parts.append({"type": kind, "text": block["text"]})
            elif block["type"] == "image":
                parts.append({"type": "image_url", "image_url": {"url": _url(block)}} if chat
                             else {"type": "input_image", "image_url": _url(block)})
            elif block["type"] == "tool_use":
                call = {"name": block["name"], "arguments": json.dumps(block["input"])}
                items.append({"role": "assistant", "content": None, "tool_calls": [{"id": block["id"], "type": "function", "function": call}]}
                             if chat else {"type": "function_call", "call_id": block["id"], **call})
            else:
                items.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": block["content"]} if chat
                             else {"type": "function_call_output", "call_id": block["tool_use_id"], "output": block["content"]})
        if parts:
            items.append({"role": message["role"], "content": parts})
    tool = {"name": "weather", "description": "The weather of a city.", "parameters": _WEATHER}
    if chat:
        out = {"model": model, "max_tokens": most, "stream": stream,
               "messages": ([{"role": "system", "content": system}] if system else []) + items}
        if stream:
            out["stream_options"] = {"include_usage": True}
        if tools:
            out["tools"] = [{"type": "function", "function": tool}]
        return out
    out = {"model": model, "max_output_tokens": most, "stream": stream, "input": items}
    if system:
        out["instructions"] = system
    if tools:
        out["tools"] = [{"type": "function", **tool}]
    return out


Kind = tuple[str, str, str, bool]  # route, model, shape, stream


def kinds(routes: Iterable[str], models: Iterable[dict[str, Any]], without: Iterable[str] = ()) -> list[Kind]:
    """Every kind of request that the models' catalog entries take."""
    out = []
    left_out = set(without)
    for route, model, shape, stream in itertools.product(routes, models, SHAPES, (False, True)):
        if shape in left_out or (shape == "picture_result" and route != "messages"):
            continue  # only a Claude-style tool result holds a picture
        if shape.startswith("picture") and "image" not in model["architecture"]["input_modalities"]:
            continue
        if shape in ("tool", "tool_result", "picture_result") and "tools" not in model["supported_parameters"]:
            continue
        out.append((route, model["id"], shape, stream))
    return out


def in_turn(of: Sequence[Kind], seed: int) -> Iterator[Kind]:
    """All of them again and again, each time in another order."""
    order = random.Random(seed)  # noqa: S311 - an order, no secret
    while True:
        yield from order.sample(of, len(of))


def cost(reply: str) -> int:
    """What the reply says that it cost, in microdollars. A stream says it last."""
    told = _COST.findall(reply)
    return int(told[-1]) if told else 0


def run(
    turns: Iterator[Kind],
    send: Callable[[str, dict[str, Any]], tuple[int, str]],
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    every: float,
    seconds: float,
    most_microdollars: int,
    say: Callable[[str], None],
) -> tuple[Counter[str], bool]:
    """Sends until the time, the money or the patience is over. False with the
    counts says that it was the patience."""
    counts: Counter[str] = Counter()
    began, slot, refused = clock(), 0, 0
    while (now := clock()) - began < seconds and counts["microdollars"] < most_microdollars:
        due = began + slot * every
        if now < due:
            sleep(due - now)
            continue
        slot = int((now - began) // every) + 1
        route, model, shape, stream = next(turns)
        status, reply = send(ROUTES[route], body(route, model, shape, stream, counts["sent"]))
        counts["sent"] += 1
        counts[f"status {status}"] += 1
        counts["microdollars"] += cost(reply)
        if status == 200:
            counts[f"answered {route} {shape} {'streamed' if stream else 'whole'}"] += 1
            refused = 0
        else:
            refused += 1
            # The start of a refusal is the service's own words, and no answer.
            say(f"{status} {route} {model} {shape} {'streamed' if stream else 'whole'}: {' '.join(reply.split())[:200]}")
            if refused == REFUSED_IN_A_ROW:
                return counts, False
        if counts["sent"] % 100 == 0:
            say(f"{counts['sent']} sent, {counts['status 200']} answered, {counts['microdollars'] / 1e6:.4f} dollars")
    return counts, True


def sender(key: str) -> Callable[[str, dict[str, Any]], tuple[int, str]]:
    def send(path: str, of: dict[str, Any]) -> tuple[int, str]:
        connection = http.client.HTTPSConnection(HOST, timeout=120)
        try:
            connection.request("POST", path, json.dumps(of), {
                "Authorization": f"Bearer {key}", "Content-Type": "application/json", "anthropic-version": "2023-06-01",
                "X-Title": "TrustedRouter bake traffic"})
            answer = connection.getresponse()
            return answer.status, answer.read().decode(errors="replace")
        except (OSError, http.client.HTTPException) as failed:
            return 0, type(failed).__name__
        finally:
            connection.close()

    return send


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--key-file", type=Path, required=True, help="holds a key of our own workspace, and nothing else")
    parser.add_argument("--routes", required=True, help=f"of {','.join(ROUTES)}, with commas")
    parser.add_argument("--models", required=True, help="model ids, with commas; cheap ones, several providers' at best")
    parser.add_argument("--without", default="", help=f"kinds to leave out, of {','.join(SHAPES)}")
    parser.add_argument("--hours", type=float, required=True)
    parser.add_argument("--every", type=float, default=5.0, help="seconds from one start to the next")
    parser.add_argument("--most-dollars", type=float, default=1.0)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    routes, wanted, without = (sorted({x for x in value.split(",") if x}) for value in (args.routes, args.models, args.without))
    if not routes or set(routes) - set(ROUTES) or set(without) - set(SHAPES):
        parser.error("no such route or kind")
    asked = urllib.request.Request(CATALOG, headers={"User-Agent": "trustedrouter-bake-traffic"})  # noqa: S310 - a constant
    with urllib.request.urlopen(asked, timeout=60) as answer:  # noqa: S310
        listed = {row["id"]: row for row in json.load(answer)["data"]}
    if missing := sorted(set(wanted) - set(listed)):
        parser.error(f"not in the catalog: {', '.join(missing)}")
    of = kinds(routes, [listed[name] for name in wanted], without)
    if not of:
        parser.error("no kind of request is left")

    def say(line: str) -> None:
        print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), line, flush=True)

    say(f"{len(of)} kinds of request, one every {args.every:g} seconds")
    counts, whole = run(in_turn(of, args.seed), sender(args.key_file.read_text().strip()), clock=time.monotonic, sleep=time.sleep,
                        every=args.every, seconds=args.hours * 3600, most_microdollars=round(args.most_dollars * 1e6), say=say)
    say(json.dumps(dict(sorted(counts.items()))))
    return 0 if whole else 1


if __name__ == "__main__":
    sys.exit(main())
