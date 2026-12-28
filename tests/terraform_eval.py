"""What the expressions of infra/ come to, for a test that has to know what
Terraform gives a machine and not only how that is written. It reads as much of
the language as infra/ uses. Anything else is an error that names it, never a
guess, but only of an expression that a test asks for. What only Google knows (an id, an address) is the resource's own name."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

INFRA = Path(__file__).resolve().parents[1] / "infra"
Scope = Mapping[str, Any]
Expression = Callable[[Scope], Any]

_SPACE = re.compile(r"(?:[^\S\n]+|(?:#|//)[^\n]*|/\*.*?\*/)*", re.S)
_TOKEN = re.compile(r'\n|"|<<-?|\d+(?:\.\d+)?(?![\w-])|[^\W\d][\w-]*|\.\.\.|[=!<>]=|&&|\|\||=>|[^\w\s]')
_WORD = re.compile(r"[^\W\d][\w-]*")
_BINARY: dict[str, tuple[int, Callable[[Any, Any], Any]]] = {
    "==": (3, lambda a, b: a == b), "!=": (3, lambda a, b: a != b),
    "<": (4, lambda a, b: a < b), ">": (4, lambda a, b: a > b), "<=": (4, lambda a, b: a <= b), ">=": (4, lambda a, b: a >= b),
    "+": (5, lambda a, b: a + b), "-": (5, lambda a, b: a - b), "*": (6, lambda a, b: a * b),
    "/": (6, lambda a, b: a / b), "%": (6, lambda a, b: a % b),
}


class Missing(LookupError):
    """A member that is not there, which try() and can() may meet."""


@dataclass
class Body:
    """What stands between two braces."""

    given: dict[str, Expression] = field(default_factory=dict)
    blocks: list[tuple[tuple[str, ...], Body]] = field(default_factory=list)


def text_of(value: Any) -> str:
    """As it is put into a text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    assert isinstance(value, str | int | float), f"{value!r} is put into a text"
    return str(value)


def _each(value: Any) -> list[tuple[Any, Any]]:
    """In Terraform's order: a map's by its keys, whatever order it is written in."""
    if isinstance(value, Mapping):
        return sorted(value.items())
    if isinstance(value, frozenset):
        return [(one, one) for one in sorted(value)]
    assert isinstance(value, list), f"{value!r} is gone through"
    return list(enumerate(value))


class _Reader:
    def __init__(self, text: str, at: int = 0) -> None:
        self.text, self.at, self.lines = text, at, True

    def peek(self) -> str:
        """What comes next. A line's end counts only where `lines` says so."""
        while True:
            space = _SPACE.match(self.text, self.at)
            assert space
            self.at = space.end()
            if self.lines or self.text[self.at:self.at + 1] != "\n":
                break
            self.at += 1
        token = _TOKEN.match(self.text, self.at)
        assert token or self.at == len(self.text), self.text[self.at:self.at + 40]
        return token[0] if token else ""

    def take(self, *expected: str) -> str:
        token = self.peek()
        assert token and (not expected or token in expected), f"{token!r} for {expected} at {self.text[self.at:self.at + 60]!r}"
        self.at += len(token)
        return token

    def word(self) -> str:
        token = self.take()
        assert _WORD.fullmatch(token), token
        return token

    def _within(self, read: Callable[[], Any], *, lines: bool) -> Any:
        before, self.lines = self.lines, lines
        read_it = read()
        self.lines = before
        return read_it

    def body(self, end: str = "") -> Body:
        body = Body()
        while (word := self.peek()) != end:
            if word == "\n":
                self.take()
                continue
            names = [self.word()]
            while self.peek() not in ("=", "{"):
                names.append(self.quoted()({}) if self.peek() == '"' else self.word())
            if self.take("=", "{") == "{":
                body.blocks.append((tuple(names), self._within(lambda: self.body("}"), lines=True)))
            else:
                (name,) = names
                assert name not in body.given, f"{name} is given twice"
                body.given[name] = self._given(end)
        if end:
            self.take(end)
        return body

    def _given(self, end: str) -> Expression:
        """An expression up to its line's end. One that is not read here is passed
        over, and is an error once somebody asks what it comes to."""
        start = self.at
        try:
            value = self.expression()
            assert self.peek() in ("\n", end), self.text[self.at:self.at + 60]
            return value
        except (AssertionError, ValueError) as error:
            self.lines, self.at = True, _end_of_expression(self.text, start, end)
            return _not_read(f"{self.text[start:self.at].strip()[:80]!r} ({error})")

    def expression(self) -> Expression:
        asked = self.binary(1)
        if self.peek() != "?":
            return asked
        self.take("?")
        one = self.expression()
        self.take(":")
        other = self.expression()
        return lambda scope: (one if _truth(asked(scope)) else other)(scope)

    def binary(self, least: int) -> Expression:
        left = self.unary()
        while True:
            sign = self.peek()
            level = {"||": 1, "&&": 2}.get(sign) or _BINARY.get(sign, (0,))[0]
            if level < least:
                return left
            self.take(sign)
            left = _joined(sign, left, self.binary(level + 1))

    def unary(self) -> Expression:
        if self.peek() == "!":
            self.take("!")
            of = self.unary()
            return lambda scope: not _truth(of(scope))
        if self.peek() == "-":
            self.take("-")
            of = self.unary()
            return lambda scope: -of(scope)
        value = self.primary()
        while self.peek() in (".", "["):
            if self.take(".", "[") == ".":
                value = _member_of(value, lambda _, name=self.take(): name)
            else:
                value = _member_of(value, self._within(self._index, lines=False))
        return value

    def _index(self) -> Expression:
        if self.peek() == "*":
            self.take("*")
            self.take("]")
            return _not_read("a splat")
        index = self.expression()
        self.take("]")
        return index

    def primary(self) -> Expression:
        word = self.peek()
        if word == '"':
            return self.quoted()
        if word.startswith("<<"):
            return self.heredoc()
        if word in ("(", "[", "{"):
            self.take()
            return self._within({"(": self._grouped, "[": self._list, "{": self._object}[word], lines=False)
        self.take()
        if word[0].isdigit():
            number = float(word) if "." in word else int(word)
            return lambda _: number
        assert _WORD.fullmatch(word), self.text[self.at - len(word):self.at + 60]
        if word in ("true", "false", "null"):
            known = {"true": True, "false": False, "null": None}[word]
            return lambda _: known
        if self.peek() == "(":
            self.take("(")
            return self._within(lambda: self._call(word), lines=False)
        return lambda scope: scope[word] if word in scope else scope[""].root(word)

    def _grouped(self) -> Expression:
        value = self.expression()
        self.take(")")
        return value

    def _call(self, name: str) -> Expression:
        arguments: list[tuple[Expression, bool]] = []
        while self.peek() != ")":
            value = self.expression()
            spread = self.peek() == "..."
            if spread:
                self.take("...")
            arguments.append((value, spread))
            if self.peek() != ")":
                self.take(",")
        self.take(")")

        def call(scope: Scope) -> Any:
            if name in ("try", "can"):
                for value, _ in arguments:
                    try:
                        found = value(scope)
                    except Missing:
                        continue
                    return True if name == "can" else found
                if name == "can":
                    return False
                raise Missing(name)
            if name == "templatefile":
                return scope[""].template(*(value(scope) for value, _ in arguments))
            assert name in _FUNCTIONS, f"the function {name} is not read here"
            given: list[Any] = []
            for value, spread in arguments:
                given.extend(value(scope) if spread else [value(scope)])
            return _FUNCTIONS[name](*given)

        return call

    def _for(self, end: str) -> Expression:
        self.take("for")
        names = [self.word()]
        if self.peek() == ",":
            self.take(",")
            names.append(self.word())
        self.take("in")
        source = self.expression()
        self.take(":")
        first = self.expression()
        second = None
        if end == "}":
            self.take("=>")
            second = self.expression()
        wanted: Expression = lambda _: True  # noqa: E731
        if self.peek() == "if":
            self.take("if")
            wanted = self.expression()
        self.take(end)

        def go(scope: Scope) -> Any:
            found: list[Any] = []
            for key, value in _each(source(scope)):
                inner = {**scope, **dict(zip(names, (value,) if len(names) == 1 else (key, value), strict=True))}
                if _truth(wanted(inner)):
                    found.append(first(inner) if second is None else (first(inner), second(inner)))
            if second is None:
                return found
            assert len(dict(found)) == len(found), "a for gives one key twice"
            return dict(found)

        return go

    def _list(self) -> Expression:
        if self.peek() == "for":
            return self._for("]")
        values: list[Expression] = []
        while self.peek() != "]":
            values.append(self.expression())
            if self.peek() != "]":
                self.take(",")
        self.take("]")
        return lambda scope: [value(scope) for value in values]

    def _object(self) -> Expression:
        if self.peek() == "for":
            return self._for("}")
        members: list[tuple[Expression, Expression]] = []
        while self.peek() != "}":
            if self.peek() == "(" or self.peek() == '"':
                key = self.primary()
            else:
                key = lambda _, name=self.word(): name  # noqa: E731
            self.take("=", ":")
            self.lines = True
            members.append((key, self.expression()))
            assert self.peek() in ("\n", ",", "}"), self.text[self.at:self.at + 60]
            self.lines = False
            if self.peek() == ",":
                self.take(",")
        self.take("}")

        def made(scope: Scope) -> dict[str, Any]:
            found = [(key(scope), value(scope)) for key, value in members]
            assert len(dict(found)) == len(found), f"an object has a member twice: {[key for key, _ in found]}"
            return dict(found)

        return made

    def quoted(self) -> Expression:
        self.take('"')
        return self.template('"')

    def heredoc(self) -> Expression:
        self.take("<<", "<<-")
        indented = self.text[self.at - 1] == "-"
        end = self.word()
        close = re.compile(rf"\n[^\S\n]*{end}(?=\n|\Z)").search(self.text, self.at)
        assert close, end
        text = self.text[self.at:close.start()].removeprefix("\n") + "\n"
        self.at = close.end()
        if indented:
            margin = min((len(line) - len(line.lstrip()) for line in text.splitlines() if line.strip()), default=0)
            text = re.sub(rf"^[^\S\n]{{{margin}}}", "", text, flags=re.M)
        return _Reader(text).template("")

    def template(self, end: str) -> Expression:
        """A text up to its end, in quotes or in a file, with what is put into it."""
        parts: list[str | Expression] = []
        while end or self.at < len(self.text):
            if end and self.text[self.at] == end:
                self.at += 1
                break
            if escaped := re.compile(r"\$\$\{|%%\{").match(self.text, self.at):
                parts.append(escaped[0][1:])
                self.at = escaped.end()
            elif self.text.startswith("${", self.at):
                self.at += 2
                parts.append(self._within(self.expression, lines=False))
                assert self._within(self.peek, lines=False) == "}", self.text[self.at:self.at + 60]
                self.at += 1
            elif end and self.text[self.at] == "\\":
                (whole,) = re.compile(r"\\u[0-9a-fA-F]{4}|\\.").findall(self.text[self.at:self.at + 6])[:1]
                parts.append(json.loads(f'"{whole}"'))
                self.at += len(whole)
            else:
                assert not self.text.startswith("%{", self.at), "a template's directive is not read here"
                assert not (end and self.text[self.at] == "\n"), "a text in quotes ends with its line"
                parts.append(self.text[self.at])
                self.at += 1
        if len(parts) == 1 and not isinstance(parts[0], str):
            return parts[0]
        return lambda scope: "".join(part if isinstance(part, str) else text_of(part(scope)) for part in parts)


_ESCAPED = re.compile(r"\\.|\$\$\{|%%\{", re.S)
_COMMENT = re.compile(r"(?:#|//)[^\n]*|/\*.*?\*/", re.S)
_HEREDOC = re.compile(r"<<-?([^\W\d][\w-]*)\n(?:.*?\n)??[^\S\n]*\1(?=\n|\Z)", re.S)


def _end_of_text(text: str, at: int) -> int:
    """Past the quote that ends the text which begins before `at`."""
    while text[at] != '"':
        if escaped := _ESCAPED.match(text, at):
            at = escaped.end()
        elif text.startswith(("${", "%{"), at):
            at = _end_of_expression(text, at + 2, "}") + 1
        else:
            at += 1
    return at + 1


def _end_of_expression(text: str, at: int, end: str = "") -> int:
    """Where an expression ends: at its line's end, or before `end`, outside of
    every bracket, text and comment. Within a text's `${` a line's end is none."""
    depth, in_text = 0, text[at - 2:at] in ("${", "%{")
    while at < len(text):
        if skipped := _COMMENT.match(text, at) or _HEREDOC.match(text, at):
            at = skipped.end()
        elif text[at] == '"':
            at = _end_of_text(text, at + 1)
        elif depth == 0 and (text[at] == end or (text[at] == "\n" and not in_text)):
            break
        else:
            depth += (text[at] in "([{") - (text[at] in ")]}")
            at += 1
    return at


def _not_read(what: str) -> Expression:
    """Of a part that no test has asked for yet."""
    def refuse(_: Scope) -> Any:
        raise AssertionError(f"{what} is not read here")

    return refuse


def _truth(value: Any) -> bool:
    assert isinstance(value, bool), f"{value!r} is asked for its truth"
    return value


def _joined(sign: str, left: Expression, right: Expression) -> Expression:
    if sign == "&&":
        return lambda scope: _truth(left(scope)) and _truth(right(scope))
    if sign == "||":
        return lambda scope: _truth(left(scope)) or _truth(right(scope))
    return lambda scope: _BINARY[sign][1](left(scope), right(scope))


def _member_of(value: Expression, name: Expression) -> Expression:
    def found(scope: Scope) -> Any:
        of, key = value(scope), name(scope)
        if isinstance(of, Resource):
            return of.get(key)
        if isinstance(of, list) and isinstance(key, int) and key < len(of):
            return of[key]
        if isinstance(of, _Named):
            return of.get(key)
        if isinstance(of, Mapping) and key in of:
            return of[key]
        raise Missing(f"{key!r} of {of!r}")

    return found


def _merge(*maps: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for one in maps for key, value in one.items()}


def _one(values: Iterable[Any]) -> Any:
    found = list(values)
    assert len(found) < 2, f"one() of {found}"
    return found[0] if found else None


def _regex(pattern: str, text: str) -> str:
    found = re.search(pattern, text)
    if not found:
        raise Missing(pattern)
    return found[0]


_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "alltrue": lambda values: all(_truth(value) for value in values),
    "contains": lambda values, value: value in values,
    "join": lambda by, values: by.join(text_of(value) for value in values),
    "length": len,
    "merge": _merge,
    "one": _one,
    "regex": _regex,
    "startswith": lambda text, start: text.startswith(start),
    "tomap": dict,
    "toset": frozenset,
    "tostring": text_of,
    "upper": str.upper,
}


class Resource:
    """One of a resource: what its block says, for its own `each`."""

    def __init__(self, name: str, body: Body, scope: Scope) -> None:
        self.name, self.body, self.scope = name, body, scope

    def get(self, name: str) -> Any:
        return self.body.given[name](self.scope) if name in self.body.given else f"{self.name}.{name}"

    def blocks(self, kind: str) -> list[Resource]:
        """Its blocks of a kind, with those that a `dynamic` one makes."""
        found = []
        for names, body in self.body.blocks:
            if names == (kind,):
                found.append(Resource(f"{self.name}.{kind}", body, self.scope))
            elif names == ("dynamic", kind):
                ((_, content),) = body.blocks
                assert set(body.given) == {"for_each"}
                found += [Resource(f"{self.name}.{kind}", content, {**self.scope, kind: {"key": key, "value": value}})
                          for key, value in _each(body.given["for_each"](self.scope))]
        return found


class _Named:
    """What is found by a name: a local, or a resource of a type."""

    def __init__(self, get: Callable[[str], Any]) -> None:
        self.get = get


@cache
def _read(text: str) -> Body:
    return _Reader(text).body()


class Infra:
    """infra/ as it stands, or with locals of other values (`local`), or with a
    resource made for other things (`each`, by "type.name"); or another folder,
    with what is given to its variables (`var`)."""

    def __init__(self, *, local: Mapping[str, Any] | None = None, each: Mapping[str, Mapping[str, Any]] | None = None,
                 folder: Path = INFRA, var: Mapping[str, Any] | None = None) -> None:
        self.folder, self._each = folder, dict(each or {})
        self._locals: dict[str, Expression] = {}
        self._resources: dict[str, Body] = {}
        self._variables: dict[str, Body] = {}
        for path in sorted(folder.glob("*.tf")):
            for names, body in _read(path.read_text(encoding="utf-8")).blocks:
                if names == ("locals",):
                    assert not self._locals.keys() & body.given.keys(), path.name
                    self._locals |= body.given
                elif names[0] == "resource":
                    self._resources[".".join(names[1:])] = body
                elif names[0] == "data":
                    self._resources[".".join(names)] = body
                elif names[0] == "variable":
                    self._variables[names[1]] = body
        self._known: dict[str, Any] = {}
        for name, value in (local or {}).items():
            assert name in self._locals, f"no local {name}"
            self._known[f"local.{name}"] = value
        assert self._each.keys() <= self._resources.keys(), self._each.keys() - self._resources.keys()
        for name, value in (var or {}).items():
            assert name in self._variables, f"no variable {name}"
            self._known[f"var.{name}"] = value

    def local(self, name: str) -> Any:
        return self._once(f"local.{name}", lambda: self._locals[name]({"": self}))

    def variable(self, name: str) -> Any:
        """What it was given, or else its default: one that has none must be given."""
        return self._once(f"var.{name}", lambda: self._variables[name].given["default"]({"": self}))

    def of(self, name: str) -> Any:
        """A resource by "type.name": itself, or its instances by their keys."""
        return self._once(name, lambda: self._made(name))

    def _once(self, name: str, make: Callable[[], Any]) -> Any:
        if name not in self._known:
            self._known[name] = make()
        return self._known[name]

    def _made(self, name: str) -> Any:
        body, scope = self._resources[name], {"": self}
        if "count" in body.given:
            return [Resource(f"{name}[{at}]", body, scope) for at in range(body.given["count"](scope))]
        if "for_each" not in body.given:
            return Resource(name, body, scope)
        each = self._each[name] if name in self._each else body.given["for_each"](scope)
        return {key: Resource(f'{name}["{key}"]', body, {**scope, "each": {"key": key, "value": value}}) for key, value in _each(each)}

    def root(self, name: str) -> Any:
        if name == "local":
            return _Named(self.local)
        if name == "var":
            return _Named(self.variable)
        if name == "path":
            return {"module": str(self.folder)}
        if name == "data":
            return _Named(lambda kind: self.root(f"data.{kind}"))
        assert any(of.startswith(f"{name}.") for of in self._resources), f"{name} is not read here"
        return _Named(lambda one: self.of(f"{name}.{one}"))

    def template(self, path: str, given: Mapping[str, Any]) -> str:
        return text_of(_Reader(Path(path).read_text(encoding="utf-8")).template("")({"": self, **given}))
