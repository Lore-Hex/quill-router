"""A Terraform file by the names of its parts, for tests. What a remark says is
not read, and neither the order of what stands in a block nor how it is laid out
makes a difference. A thing that is given twice is refused, as Terraform does."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

_SKIP = re.compile(r"[^\S\n]+|(?:#|//)[^\n]*|/\*.*?\*/", re.S)
_WORD = re.compile(r"[\w-]+|[=!<>]=|&&|\|\||=>|[^\w\s]")


@dataclass
class Body:
    """What stands between two braces: what is given a value, as its text without
    the space around its parts, and the blocks by their type and labels."""

    given: dict[str, str] = field(default_factory=dict)
    blocks: list[tuple[tuple[str, ...], Body]] = field(default_factory=list)

    def only(self, *names: str) -> Body:
        found = [body for of, body in self.blocks if of == names]
        assert len(found) == 1, f"{len(found)} blocks {' '.join(names)}"
        return found[0]

    def string(self, name: str) -> str:
        """A text that is written out, not made of others."""
        value = json.loads(self.given[name])
        assert isinstance(value, str) and "${" not in value, value
        return value

    def mapping(self, name: str) -> dict[str, str]:
        """Of an object that is written out, each member's text."""
        parts = _parts(self.given[name])
        assert parts[0] == "{" and _end(parts, 0) == len(parts), self.given[name]
        body, _ = _body(parts, 1)
        assert not body.blocks
        return body.given


def _string(text: str, at: int) -> int:
    """Where the text in quotes that begins here ends, with the quotes in what it puts in."""
    at += 1
    while text[at] != '"':
        if text[at] == "\\":
            at += 2
        elif text.startswith("${", at):
            deep, at = 1, at + 2
            while deep:
                deep += {"{": 1, "}": -1}.get(text[at], 0)
                at = _string(text, at) if text[at] == '"' else at + 1
        else:
            at += 1
    return at + 1


def _parts(text: str) -> list[str]:
    parts, at = [], 0
    while at < len(text):
        if skipped := _SKIP.match(text, at):
            at = skipped.end()
            continue
        assert not text.startswith("<<", at), "a heredoc is not read here"
        if text[at] == "\n":
            end = at + 1
        elif text[at] == '"':
            end = _string(text, at)
        else:
            word = _WORD.match(text, at)
            assert word is not None, text[at:at + 40]
            end = word.end()
        parts.append(text[at:end])
        at = end
    return parts


def _end(parts: list[str], at: int) -> int:
    """After the bracket that closes the one that is here."""
    deep = 0
    while True:
        deep += (parts[at] in "([{") - (parts[at] in ")]}")
        at += 1
        if not deep:
            return at


def _value(parts: list[str]) -> str:
    """Without its lines, which part the members of an object as a comma does."""
    out: list[str] = []
    within: list[str] = []
    for part in parts:
        if part in "([{":
            within.append(part)
        elif part in ")]}":
            within.pop()
            if out[-1] == ",":
                out.pop()
        elif part == "\n":
            part = "," if within[-1:] == ["{"] else ""
        if part and not (part == "," and out[-1] in ("{", ",")):
            out.append(part)
    return "".join(out)


def _body(parts: list[str], at: int) -> tuple[Body, int]:
    """What stands from here to the brace that closes it, or to the end."""
    body = Body()
    while at < len(parts) and parts[at] != "}":
        if parts[at] in ("\n", ","):
            at += 1
            continue
        names = []
        while parts[at] not in ("=", ":", "{"):
            names.append(json.loads(parts[at]) if parts[at][0] == '"' else parts[at])
            at += 1
        if parts[at] == "{":
            inner, at = _body(parts, at + 1)
            body.blocks.append((tuple(names), inner))
        else:
            [name] = names
            start = at = at + 1
            while at < len(parts) and parts[at] not in ("\n", ",", "}"):
                at = _end(parts, at) if parts[at] in "([{" else at + 1
            assert name not in body.given, f"{name} is given twice"
            body.given[name] = _value(parts[start:at])
        assert at <= len(parts)
    return body, at + 1


def read(text: str) -> Body:
    return _body(_parts(text), 0)[0]


def tokens(text: str) -> list[str]:
    """What a condition or a filter is made of, without the space around it: that within quotes counts."""
    return re.findall(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'|[\w.]+|[^\w\s]', text)
