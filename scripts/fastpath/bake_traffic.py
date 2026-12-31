"""Sends small, varied requests of our own, so that a size under count does not
have to wait for customers (docs/runbooks/fastpath-deploy.md, "Traffic of our own").

    bake_traffic.py --key-file FILE --routes messages --models a/b,c/d --hours 4
                    --every 5 --most-dollars 1 [--without picture,picture_result]

The requests go through the public gateway like anyone's, with the key in FILE,
which is never printed, and neither is a word of any reply. They take turns
through every pair of a route and a model, streamed and not, and the kinds in
SHAPES, as far as the model's catalog entry takes them, in an order that --seed
gives. One starts EVERY seconds after the last one did, or when that one is over
if it takes longer.

None starts once the time is over, which counts from the first, and one that is
under way then is given up ANSWER_SECONDS after it began. None starts either
once what they cost reaches the limit. A request that doesn't say what it cost
counts as the most that it can have. REFUSED_IN_A_ROW requests in a row without
a whole answer end it too, with exit code 1: then something is wrong with them
or with the service.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import itertools
import json
import math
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
from typing import Any, NamedTuple

HOST = "api.trustedrouter.com"
CATALOG = "https://trustedrouter.com/v1/models?view=compact"
ROUTES = {"chat": "/v1/chat/completions", "responses": "/v1/responses", "messages": "/v1/messages"}
REFUSED_IN_A_ROW = 8
ANSWER_SECONDS = 120.0
_THINGS = ("tree", "river", "metal", "bird", "city", "spice", "planet", "tool", "fish", "stone")
_WEATHER = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
_KEY = re.compile(r"[\x21-\x7e]{8,512}")
_ERROR_TYPE = re.compile(r"[a-z_]{1,60}")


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
                parts.append({"type": "text" if chat else "input_text", "text": block["text"]})
            elif block["type"] == "image":
                parts.append({"type": "image_url", "image_url": {"url": _url(block)}} if chat
                             else {"type": "input_image", "image_url": _url(block), "detail": "auto"})
            elif block["type"] == "tool_use":
                call = {"name": block["name"], "arguments": json.dumps(block["input"])}
                items.append({"role": "assistant", "content": None, "tool_calls": [{"id": block["id"], "type": "function", "function": call}]}
                             if chat else {"type": "function_call", "call_id": block["id"], **call})
            else:
                items.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": block["content"]} if chat
                             else {"type": "function_call_output", "call_id": block["tool_use_id"], "output": block["content"]})
        if parts:
            said = not chat and message["role"] == "assistant"  # Responses takes an old answer as a plain text
            items.append({"role": message["role"], "content": parts[0]["text"] if said else parts})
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
        out["tools"] = [{"type": "function", "strict": False, **tool}]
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


class Reply(NamedTuple):
    """What came of a request."""

    status: int  # 0: no answer came
    whole: bool  # answered to its end, or to the most tokens that it asked for
    cost: int | None  # in microdollars; None: it doesn't say
    error: str = ""  # the type of a refusal


def _charge(event: Any) -> int | None:
    """What an event of a stream, or a whole reply, says that the request cost."""
    for holder in (event, event.get("response")):
        usage = holder.get("usage") if isinstance(holder, dict) else None
        told = usage.get("total_cost_microdollars") if isinstance(usage, dict) else None
        if type(told) is int and told >= 0:
            return told
    return None


def _ended(route: str, event: dict[str, Any], stream: bool) -> bool:
    """Whether the event, or the whole reply, ends an answer as it should."""
    if route == "messages":
        return event.get("type") == "message_stop" if stream else event.get("type") == "message" and bool(event.get("stop_reason"))
    if route == "chat":  # a stream of it ends in [DONE], after a reason
        return any(choice.get("finish_reason") for choice in event.get("choices") or [])
    if stream and event.get("type") not in ("response.completed", "response.incomplete"):
        return False
    answer = event["response"] if stream else event
    cut_off = answer.get("status") == "incomplete" and (answer.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
    return answer.get("status") == "completed" or cut_off


def read(route: str, stream: bool, status: int, text: str) -> Reply:
    """What a reply says of itself, and nothing of what it answers."""
    try:
        if status != 200:
            error = json.loads(text)["error"].get("type")
            named = isinstance(error, str) and _ERROR_TYPE.fullmatch(error)
            return Reply(status, False, None, error if named else "")
        lines = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")] if stream else [text]
        done = stream and bool(lines) and lines[-1] == "[DONE]"
        events = [json.loads(line) for line in (lines[:-1] if done else lines)]
        charges = [charge for event in events if (charge := _charge(event)) is not None]
        failed = any(event.get("error") or event.get("type") in ("error", "response.failed") for event in events)
        ended = any(_ended(route, event, stream) for event in events) and (done or not stream or route != "chat")
        return Reply(status, ended and not failed, charges[-1] if charges else None)
    except (ValueError, KeyError, TypeError, AttributeError):  # no JSON, or not of the form
        return Reply(status, False, None)


def most_cost(prices: dict[str, Any], request: dict[str, Any]) -> int:
    """More than the request can cost by the model's list prices, in
    microdollars: a token for every byte of it and 2,000 for a picture, all that
    it may be answered with, and the half of that again."""
    asked = len(json.dumps(request)) + 2000
    answered = request.get("max_tokens") or request["max_output_tokens"]
    return math.ceil(1.5e6 * (asked * float(prices["prompt"]) + answered * float(prices["completion"])))


def run(
    turns: Iterator[Kind],
    send: Callable[[str, bool, dict[str, Any]], Reply],
    *,
    prices: dict[str, dict[str, Any]],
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
    over, due, refused = clock() + seconds, clock(), 0
    while (now := clock()) < over and counts["microdollars"] < most_microdollars:
        if now < due:
            sleep(min(due, over) - now)
            continue
        due = now + every
        route, model, shape, stream = next(turns)
        request = body(route, model, shape, stream, counts["sent"])
        reply = send(route, stream, request)
        kind = f"{route} {shape} {'streamed' if stream else 'whole'}"
        counts["sent"] += 1
        counts[f"status {reply.status}"] += 1
        # The gateway refuses with a 4xx before it holds or bills anything.
        free = 400 <= reply.status < 500
        if reply.cost is None and not free:
            counts["no cost told"] += 1
        counts["microdollars"] += reply.cost if reply.cost is not None else 0 if free else most_cost(prices[model], request)
        if reply.whole:
            counts["answered"] += 1
            counts[f"answered {kind}"] += 1
            refused = 0
        else:
            refused += 1
            say(f"not answered: {kind} {model} status {reply.status} {reply.error}".rstrip())
        if counts["sent"] % 100 == 0:
            say(f"{counts['sent']} sent, {counts['answered']} answered, {counts['microdollars'] / 1e6:.4f} dollars")
        if refused == REFUSED_IN_A_ROW:
            return counts, False
    return counts, True


def sender(key: str, *, clock: Callable[[], float] = time.monotonic,
           connect: Callable[..., Any] = http.client.HTTPSConnection) -> Callable[[str, bool, dict[str, Any]], Reply]:
    """Posts to HOST and nowhere else: http.client follows no redirect."""

    def send(route: str, stream: bool, request: dict[str, Any]) -> Reply:
        until = clock() + ANSWER_SECONDS
        connection = connect(HOST, timeout=ANSWER_SECONDS)
        text, status = b"", 0
        try:
            connection.request("POST", ROUTES[route], json.dumps(request), {
                "Authorization": f"Bearer {key}", "Content-Type": "application/json", "anthropic-version": "2023-06-01",
                "X-Title": "TrustedRouter bake traffic"})
            answer = connection.getresponse()
            status = answer.status
            while more := answer.read1(65536):
                text += more
                if clock() >= until:
                    break  # not to its end, and read() sees that
        except (OSError, http.client.HTTPException):
            pass  # what came of it is read all the same: it may say what it cost
        finally:
            connection.close()
        return read(route, stream, status, text.decode(errors="replace"))

    return send


def catalog() -> dict[str, dict[str, Any]]:
    asked = urllib.request.Request(CATALOG, headers={"User-Agent": "trustedrouter-bake-traffic"})  # noqa: S310 - a constant
    with urllib.request.urlopen(asked, timeout=60) as answer:  # noqa: S310
        return {row["id"]: row for row in json.load(answer)["data"]}


def _limit(text: str) -> float:
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("must be a number above 0")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--key-file", type=Path, required=True, help="holds a key of our own workspace, and nothing else")
    parser.add_argument("--routes", required=True, help=f"of {','.join(ROUTES)}, with commas")
    parser.add_argument("--models", required=True, help="model ids, with commas; cheap ones, several providers' at best")
    parser.add_argument("--without", default="", help=f"kinds to leave out, of {','.join(SHAPES)}")
    parser.add_argument("--hours", type=_limit, required=True)
    parser.add_argument("--every", type=_limit, default=5.0, help="seconds from one start to the next, at least")
    parser.add_argument("--most-dollars", type=_limit, default=1.0)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    routes, wanted, without = (sorted({x for x in value.split(",") if x}) for value in (args.routes, args.models, args.without))
    if not routes or set(routes) - set(ROUTES) or set(without) - set(SHAPES):
        parser.error("no such route or kind")
    key = args.key_file.read_text().strip()
    if not _KEY.fullmatch(key):
        parser.error("the key file must hold one key and nothing else")
    listed = catalog()
    if missing := sorted(name for name in wanted if listed.get(name, {}).get("architecture", {}).get("output_modalities") != ["text"]):
        parser.error(f"not in the catalog, or not for text: {', '.join(missing)}")
    of = kinds(routes, [listed[name] for name in wanted], without)
    if not of:
        parser.error("no kind of request is left")

    def say(line: str) -> None:
        print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), line, flush=True)

    say(f"{len(of)} kinds of request, one every {args.every:g} seconds")
    counts, patient = run(in_turn(of, args.seed), sender(key), prices={name: listed[name]["pricing"] for name in wanted},
                          clock=time.monotonic, sleep=time.sleep, every=args.every, seconds=args.hours * 3600,
                          most_microdollars=round(args.most_dollars * 1e6), say=say)
    say(json.dumps(dict(sorted(counts.items()))))
    return 0 if patient else 1


if __name__ == "__main__":
    sys.exit(main())
