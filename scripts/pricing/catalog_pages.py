"""Collect provider-declared inventory pages without changing the request's authority or filters."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from functools import lru_cache
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger("pricing")

_MAX_PAGES = 256
_MAX_FIELD_NODES = 50_000  # objects and lists of a reply that price_fields looks into
_ROW_KEYS = ("data", "models", "result", "items", "endpoints", "publisherModels")
_CURSORS = {"next_cursor": "cursor", "nextCursor": "cursor",
            "nextPageToken": "pageToken", "next_page_token": "page_token"}
_PRICE_WORDS = frozenset(("price", "prices", "pricing", "cost", "costs", "rate", "rates", "tariff", "usd"))
_PLAIN_WORDS = frozenset(
    "1k 1m amount asap audio base batch by cache cached character characters completion context creation currency "
    "default discounted flex hour image images input k list long m max million min minute offpeak on output page peak "
    "per priority prompt read request retail second standard text threshold tier tiered tiers token tokens type unit "
    "value video write".split()
)
_PAGE_PARAMS = {"page", "offset", "after", "after_id", "cursor", "pageToken", "page_token"}


def _replace_param(url: str, name: str, value: str) -> str:
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != name]
    return urlunsplit(parts._replace(query=urlencode([*pairs, (name, value)])))


def _link(url: str, href: str, *, numbered_document: bool = False) -> str:
    base = urlsplit(url)
    if not href.strip() or "\\" in href or any(ord(ch) < 32 for ch in href):
        raise ValueError("invalid catalog continuation")
    dest = urlsplit(urljoin(url, href))
    path_ok = base.path == dest.path
    if numbered_document and not path_ok:
        prev = re.fullmatch(r"(.*)/page/([1-9][0-9]*)/?", base.path)
        nxt = re.fullmatch(r"(.*)/page/([1-9][0-9]*)/?", dest.path)
        directory, index = (prev[1], int(prev[2])) if prev else (base.path.rstrip("/"), 1)
        path_ok = nxt is not None and nxt[1] == directory and int(nxt[2]) == index + 1
    if (base.scheme != "https" or (base.scheme, base.netloc) != (dest.scheme, dest.netloc)
            or not path_ok or dest.fragment or dest.username is not None):
        raise ValueError("catalog continuation changed origin or path")
    def filters(query: str) -> list[tuple[str, str]]:
        return sorted((k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k not in _PAGE_PARAMS)
    if filters(base.query) != filters(dest.query):
        raise ValueError("catalog continuation changed account or model filters")
    return dest.geturl()


def _one(block: dict[str, Any], *names: str) -> Any:
    """What the block says by these names of one thing. One that is empty says nothing."""
    said = [block[name] for name in names if block.get(name) is not None and block[name] != ""]
    if any(other != said[0] for other in said):
        raise ValueError("catalog contradicts itself about its pages")
    return said[0] if said else None


def _next_page(url: str, body: Any, http_next: str | None, page: int) -> str | None:
    if http_next:
        return _link(url, http_next)
    if not isinstance(body, dict):
        return None
    links = body.get("links")
    for obj in (body, body.get("pagination"), body.get("result_info"), body.get("meta"), links,
                links.get("pages") if isinstance(links, dict) else None):
        if not isinstance(obj, dict):
            continue
        targets = set()
        for name in ("next", "next_page_url", "next_url", "NextPageLink"):
            link = obj.get(name)
            if isinstance(link, dict) and (link.keys() & {"href", "url"} or not link):
                link = _one(link, "href", "url")
            if link is not None and link != "":
                if not isinstance(link, str):
                    raise ValueError("unsupported catalog next link")
                targets.add(_link(url, link))
        if len(targets) > 1:
            raise ValueError("catalog contradicts itself about its pages")
        if targets:
            return targets.pop()
        token = _one(obj, *_CURSORS)
        if token is not None:
            if not isinstance(token, str):
                raise ValueError("invalid catalog cursor")
            return _replace_param(url, next(param for name, param in _CURSORS.items() if obj.get(name) == token), token)
        n = _one(obj, "current_page", "page")
        total = _one(obj, "total_pages", "last_page")
        if total is None and "total_count" in obj and n is not None:
            count, size = obj["total_count"], obj.get("per_page")
            if type(count) is not int or type(size) is not int or size < 1 or count < 0:
                raise ValueError("invalid catalog count or page size")
            total = max(1, (count + size - 1) // size)
        if total is not None:
            if type(n) is not int or type(total) is not int or n != page or not n <= total <= _MAX_PAGES:
                raise ValueError("inconsistent catalog page metadata")
            if n < total:
                return _replace_param(url, "page", str(n + 1))
        numbered = obj.get("next_page")
        if numbered is not None:
            if type(numbered) is not int or numbered != page + 1:
                raise ValueError("invalid next catalog page")
            return _replace_param(url, "page", str(numbered))
        more = _one(obj, "has_more", "hasMore")
        if more is True and isinstance(obj.get("last_id"), str) and obj["last_id"]:
            return _replace_param(url, "after_id", obj["last_id"])
        if more is not None and more is not False:
            raise ValueError("catalog advertises more rows without a supported cursor")
    return None


# RFC 8288: <target>; name=token; name="quoted, with any of ;,= in it"
_LINK_PARAM = r"""\s*;\s*([^\s=;,"]*)(?:\s*=\s*("(?:[^"\\]|\\.)*"|[^\s;,"]*))?"""
_LINK_VALUE = re.compile(rf"[\s,]*<([^<>]*)>((?:{_LINK_PARAM})*)\s*(?=,|$)")


def _http_next(response: object) -> str | None:
    """The target of the Link header's rel=next. httpx's own reading of the
    header loses a rel that stands behind another parameter with a "=" in it."""
    headers = getattr(response, "headers", None)
    header = (headers.get("link") or "") if headers is not None else ""
    targets, at = set(), 0
    while header[at:].strip(" \t,"):
        link = _LINK_VALUE.match(header, at)
        if link is None:
            if "next" in header[at:].lower():
                raise ValueError("catalog Link header cannot be read")
            break
        for name, value in re.findall(_LINK_PARAM, link[2]):
            if name.lower() == "rel" and "next" in value.strip('"').lower().split():  # One of several, in any case.
                targets.add(link[1])
        at = link.end()
    if len(targets) > 1:
        raise ValueError("catalog Link header has two next pages")
    return next(iter(targets), None)


class TextResponse(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def text(self) -> str: ...
    def raise_for_status(self) -> object: ...


def collect_text_pages(
    url: str, first: TextResponse, get_next: Callable[[str], TextResponse],
) -> str:
    """Follow declared pagination, not ordinary links to the next documentation chapter."""
    texts: list[str] = []
    seen = {url}
    size = 0
    response = first
    for _ in range(_MAX_PAGES):
        source = response.text
        size += len(source)
        if size > 32_000_000 or (texts and (not source.strip() or source in texts)):
            raise ValueError("catalog document pagination made no progress or exceeded size limit")
        texts.append(source)
        link = _http_next(response)
        if not link and re.search(r"""\brel\s*=\s*["']?next\b""", source, flags=re.I):
            tags = BeautifulSoup(source, "html.parser").select("link[rel~=next][href], a[rel~=next][href]")
            targets = {str(tag["href"]) for tag in tags}
            if len(targets) > 1:
                raise ValueError("conflicting next catalog documents")
            link = next(iter(targets), None)
        if not link:
            return "\n".join(texts)
        dest = urlsplit(urljoin(url, link))
        # Documentation generators also mark the next article rel=next.
        # Never crawl it with the current page's credentials or treat it as pricing.
        numbered = re.search(r"/page/[0-9]+/?$", dest.path) is not None
        if not numbered and dest.path != urlsplit(url).path and not any(
            k in _PAGE_PARAMS for k, _ in parse_qsl(dest.query)
        ):
            return "\n".join(texts)
        target = _link(url, link, numbered_document=numbered)
        if target in seen or len(seen) == _MAX_PAGES:
            raise ValueError("catalog document pagination loop or page limit exceeded")
        seen.add(target)
        url, response = target, get_next(target)
        if 300 <= response.status_code < 400:
            raise ValueError("catalog document continuation redirected")
        response.raise_for_status()
    raise AssertionError("unreachable")


def _page_contract(payload: Any) -> tuple[str, Any, Any] | None:
    """A numbered feed cannot lose or change its advertised extent mid-walk."""
    if isinstance(payload, dict):
        for key in ("pagination", "result_info", "meta", ""):
            block = payload.get(key) if key else payload
            if isinstance(block, dict) and ("page" in block or "current_page" in block):
                for total in ("total_pages", "last_page", "total_count"):
                    if block.get(total) is not None:
                        return key, block[total], block.get("per_page")
    return None


def price_fields(payload: Any) -> list[str]:
    """The price-like field names in a JSON reply, each with the fields in it: "pricing.input".

    The refresh's log is public, and a reply can use a private name as a key.
    So a name is returned only if it is made wholly of the words above, and
    within a price field another one is a "?". A value never is.
    """
    allowed = _PRICE_WORDS | _PLAIN_WORDS
    found: set[str] = set()
    todo: list[tuple[Any, str]] = [(payload, "")]
    for _ in range(_MAX_FIELD_NODES):
        if not todo:
            break
        value, inside = todo.pop()
        if isinstance(value, list):
            todo.extend((item, inside) for item in reversed(value) if isinstance(item, dict | list))
        if not isinstance(value, dict):
            continue
        for name, item in value.items():
            words = set(re.sub(r"(?<=[a-z])(?=[A-Z0-9])", "_", name).lower().split("_"))
            plain = re.fullmatch(r"[A-Za-z0-9_]{1,40}", name) is not None and words <= allowed
            path = ""
            if inside or (plain and words & _PRICE_WORDS):
                path = inside + (name if plain else "?")
                if not item or not isinstance(item, dict | list) or path.count(".") == 3:
                    found.add(path)
                    continue
                if isinstance(item, list) and not isinstance(item[0], dict | list):
                    found.add(path)
            if isinstance(item, dict | list):
                todo.append((item, path and path + "."))
    return sorted(found)[:20]


@lru_cache(maxsize=1024)
def _say_price_fields(host: str | None, names: tuple[str, ...]) -> None:
    """Once for each host and answer: some hosts are asked for every model by itself."""
    log.info("pricing.list host=%s price_fields=%s", host, ",".join(names) or "none")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(out := dict(pairs)) != len(pairs):
        raise ValueError("catalog reply names a field twice")
    return out


def collect_catalog(
    url: str, first: httpx.Response, get_next: Callable[[str], httpx.Response], *, strict: bool = False,
) -> tuple[Any, bool]:
    """Return a complete list or raise. A partial read must never feed the manifest writer.

    ``strict`` also raises for a field that an object has twice, of which a plain
    reader silently takes the last, and for a declared row count that is no whole number.
    """
    response = first
    seen_urls = {url}
    seen_pages: set[bytes] = set()
    seen_ids: set[str] = set()
    combined: list[Any] = []
    row_key: tuple[str, ...] = ()
    expected_count: int | None = None
    contract: tuple[str, Any, Any] | None = None
    for page in range(1, _MAX_PAGES + 1):
        response.raise_for_status()
        if getattr(response, "status_code", 200) == 206:
            raise ValueError("catalog reply is only part of the list")
        payload = json.loads(response.content, object_pairs_hook=_unique) if strict else response.json()
        if page == 1:
            # So that a person can see which lists carry prices that we still read from a page.
            _say_price_fields(urlsplit(url).hostname, tuple(price_fields(payload)))
            contract = _page_contract(payload)
        elif _page_contract(payload) != contract:
            raise ValueError("catalog pagination contract changed between pages")
        nested = payload.get("data") if isinstance(payload, dict) else None
        target = _next_page(url, payload, _http_next(response), page)
        if target is None and isinstance(nested, dict):
            target = _next_page(url, nested, None, page)
        if isinstance(payload, dict):
            counts = []
            for block in (payload, payload.get("result_info"), payload.get("pagination"), payload.get("meta")):
                if isinstance(block, dict):
                    declared = [block[k] for k in ("total_count", "total_items", "total") if block.get(k) is not None]
                    counts.extend(count for count in declared if type(count) is int)
                    if strict and any(type(count) is not int for count in declared):
                        raise ValueError("catalog row count cannot be read")
            if counts:
                if len(set(counts)) != 1 or counts[0] < 0 or (expected_count is not None and expected_count != counts[0]):
                    raise ValueError("catalog row count changed during pagination")
                expected_count = counts[0]
        if page == 1 and target is None and expected_count is None:
            return payload, False
        if isinstance(payload, dict) and {"signature", "signatures", "signed"} & payload.keys():
            raise ValueError("signed catalog pages require provider-specific verification")
        if isinstance(payload, list):
            key, rows = (), payload
        elif isinstance(payload, dict):
            keys = [(k,) for k in _ROW_KEYS if isinstance(payload.get(k), list)]
            if isinstance(nested, dict):
                keys.extend(("data", k) for k in _ROW_KEYS if isinstance(nested.get(k), list))
            if len(keys) != 1:
                raise ValueError("unrecognized paginated catalog row collection")
            key = keys[0]
            rows = nested[key[-1]] if len(key) == 2 else payload[key[0]]
        else:
            raise ValueError("invalid paginated catalog")
        if page > 1 and key != row_key:
            raise ValueError("catalog row collection changed between pages")
        row_key = key
        fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).digest()
        if fingerprint in seen_pages or (target is not None and not rows):
            raise ValueError("catalog page made no progress")
        seen_pages.add(fingerprint)
        ids = {r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
        if ids & seen_ids:
            raise ValueError("catalog model identity repeated across pages")
        seen_ids.update(ids)
        combined.extend(rows)
        if len(combined) > 250_000:
            raise ValueError("catalog row limit exceeded")
        if target is None:
            if expected_count is not None and len(combined) != expected_count:
                raise ValueError("catalog ended before its declared row count matched")
            if page == 1:
                return payload, False
            if len(key) == 2:
                return {**payload, "data": {**nested, key[-1]: combined}}, True
            return (combined if not key else {**payload, key[0]: combined}), True
        if target in seen_urls or page == _MAX_PAGES:
            raise ValueError("catalog pagination loop or page limit exceeded")
        seen_urls.add(target)
        url, response = target, get_next(target)
    raise AssertionError("unreachable")


def catalog_get(client: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
    """Like client.get for list endpoints, preserving provider-specific first-response errors."""
    first = client.get(url, **kwargs)
    if not 200 <= getattr(first, "status_code", 200) < 300:
        return first
    payload, paginated = collect_catalog(
        url, first, lambda target: client.get(target, **{**kwargs, "follow_redirects": False}),
    )
    if not paginated:
        return first
    return httpx.Response(200, json=payload, request=httpx.Request("GET", url))


def lists_endpoint(row: dict[str, Any], path: str) -> bool:
    """Whether a feed's model row lists this API path, whatever else it lists.

    A provider may add paths to a model without changing the reviewed one.
    The caller still checks the price and billing unit separately.
    """
    endpoints = row.get("endpoints")
    return isinstance(endpoints, list) and path in endpoints
