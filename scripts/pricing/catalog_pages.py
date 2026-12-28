"""Collect provider-declared inventory pages without changing the request's authority or filters."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from functools import lru_cache
from typing import Any, Protocol
from urllib.parse import SplitResult, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
_BLOCKS = ("pagination", "result_info", "meta", "links")
_LINKS = ("next", "next_page_url", "next_url", "NextPageLink", "next_page")
_COUNTS = ("total_count", "total_items", "total")
_PAGING = frozenset((
    *_ROW_KEYS, *_CURSORS, *_BLOCKS, *_LINKS, *_COUNTS, "pages", "page", "current_page", "total_pages", "last_page",
    "per_page", "has_more", "hasMore", "last_id"))
_PARAM = r"""\s*;\s*([\w!#$%&'*+.^`|~-]+)(?:\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s;,"]+)))?"""
_LINK_ITEM = re.compile(rf"[\s,]*<([^<>]*)>((?:{_PARAM})*)\s*(?:,|\Z)")
_LINK_PARAM = re.compile(_PARAM)


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == {}


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of a reply. Of a field given twice json keeps the last, which may lose the next page."""
    fields = dict(pairs)
    if len(fields) < len(pairs):
        names = [name for name, _ in pairs]
        if any(names.count(name) > 1 for name in _PAGING & fields.keys()):
            raise ValueError("catalog names a field twice")
    return fields


def _join(url: str, href: str) -> SplitResult:
    try:
        return urlsplit(urljoin(url, href))
    except ValueError:  # Its text has a part of the address in it.
        raise ValueError("invalid catalog continuation") from None


def _url_key(url: str) -> tuple[Any, ...]:
    """Equal for two addresses that differ only in the order of their parameters."""
    p = urlsplit(url)
    pairs = parse_qsl(p.query, keep_blank_values=True, errors="surrogateescape")
    return p.scheme, p.netloc, p.path, sorted(pairs, key=lambda pair: pair[0])


def _blocks(payload: Any) -> list[dict[str, Any]]:
    """Every object of a reply that can speak of its pages."""
    found: list[Any] = []
    for root in (payload, payload.get("data") if isinstance(payload, dict) else None):
        if isinstance(root, dict):
            links = root.get("links")
            found += [root, *(root.get(name) for name in _BLOCKS)]
            if isinstance(links, dict):
                found.append(links.get("pages"))
            elif isinstance(links, list):
                found += [{"next": link} for link in links
                          if isinstance(link, dict) and re.search(r"\bnext\b", str(link.get("rel")), re.I)]
    return [block for block in found if isinstance(block, dict)]


def _replace_param(url: str, name: str, value: str) -> str:
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != name]
    return urlunsplit(parts._replace(query=urlencode([*pairs, (name, value)])))


def _link(url: str, href: str, *, numbered_document: bool = False) -> str:
    base = urlsplit(url)
    if not href.strip() or "\\" in href or any(ord(ch) < 32 for ch in href):
        raise ValueError("invalid catalog continuation")
    dest = _join(url, href)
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


def _next_page(url: str, body: Any, http_next: list[str], page: int) -> tuple[str | None, int | None]:
    """Where the next page is, if there is one, and how many there are, if the reply says so.

    The Link header, a link, a cursor, next_page and the pages' numbers say where
    it is, and all of them have to say the same. has_more only says that there is
    one: the last_id beside it counts when nothing else says where.
    """
    targets = [_link(url, href) for href in http_next]
    after: list[str] = []
    pages: set[int] = set()
    more = False
    for obj in _blocks(body):
        for name in _LINKS:
            link = obj.get(name)
            if isinstance(link, dict) and link:
                link = link.get("href", False)
            if _empty(link):
                continue
            if name == "next_page" and type(link) is int:
                if link != page + 1:
                    raise ValueError("invalid next catalog page")
                targets.append(_replace_param(url, "page", str(link)))
            elif isinstance(link, str):
                targets.append(_link(url, link))
            else:
                raise ValueError("unsupported catalog next link")
        for name, param in _CURSORS.items():
            if not _empty(token := obj.get(name)):
                if not isinstance(token, str):
                    raise ValueError("invalid catalog cursor")
                targets.append(_replace_param(url, param, token))
        here = [obj[k] for k in ("current_page", "page") if not _empty(obj.get(k))]
        totals = [obj[k] for k in ("total_pages", "last_page") if not _empty(obj.get(k))]
        if here and not totals and not _empty(count := obj.get("total_count")):
            size = obj.get("per_page")
            if type(count) is not int or type(size) is not int or size < 1 or count < 0:
                raise ValueError("invalid catalog count or page size")
            totals = [max(1, (count + size - 1) // size)]
        if totals:
            if (not here or any(type(n) is not int or n != page for n in here)
                    or any(type(n) is not int or not page <= n <= _MAX_PAGES for n in totals)):
                raise ValueError("inconsistent catalog page metadata")
            pages.update(totals)
        for name in ("has_more", "hasMore"):
            if (flag := obj.get(name)) is True:
                more = True
                if isinstance(obj.get("last_id"), str) and obj["last_id"]:
                    after.append(_replace_param(url, "after_id", obj["last_id"]))
            elif flag is not False and not _empty(flag):
                raise ValueError("catalog advertises more rows without a supported cursor")
    if len(pages) > 1:
        raise ValueError("inconsistent catalog page metadata")
    last = next(iter(pages), None)
    if last is not None and page < last:
        targets.append(_replace_param(url, "page", str(page + 1)))
    targets = targets or after
    if more and not targets:
        raise ValueError("catalog advertises more rows without a supported cursor")
    if any(_url_key(target) != _url_key(targets[0]) for target in targets):
        raise ValueError("conflicting catalog continuation signs")
    return (targets[0] if targets else None), last


def _http_next_links(response: object) -> list[str]:
    """The Link header's rel=next (RFC 8288). httpx loses a link that has "=" in another parameter."""
    headers = getattr(response, "headers", None) or {}
    raw = ", ".join(value for name, value in headers.items() if name.lower() == "link")
    found: list[str] = []
    pos = 0
    while item := _LINK_ITEM.match(raw, pos):
        pos = item.end()
        given: dict[str, str] = {}
        for name, quoted, plain in _LINK_PARAM.findall(item[2]):
            given.setdefault(name.lower(), re.sub(r"\\(.)", r"\1", quoted) or plain.strip("'"))
        # The first rel counts, and a link with an anchor is not one of this page.
        if "next" in given.get("rel", "").lower().split() and "anchor" not in given:
            found.append(item[1])
    if raw[pos:].strip(" \t,") and re.search(r"\bnext\b", raw, re.I):
        raise ValueError("invalid catalog Link header")
    return found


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
        http_links = _http_next_links(response)
        keys = [_url_key(_join(url, href).geturl()) for href in http_links]
        if any(key != keys[0] for key in keys):
            raise ValueError("conflicting next catalog documents")
        link = http_links[0] if http_links else None
        if link is None and re.search(r"""\brel\s*=\s*["']?next\b""", source, flags=re.I):
            tags = BeautifulSoup(source, "html.parser").select("link[rel~=next][href], a[rel~=next][href]")
            targets = {str(tag["href"]) for tag in tags}
            if len(targets) > 1:
                raise ValueError("conflicting next catalog documents")
            link = next(iter(targets), None) or None
        if link is None:
            return "\n".join(texts)
        dest = _join(url, link)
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


def collect_catalog(
    url: str, first: httpx.Response, get_next: Callable[[str], httpx.Response],
) -> tuple[Any, bool]:
    """Return a complete list or raise. A partial read must never feed the manifest writer."""
    response = first
    seen_urls = [_url_key(url)]
    seen_pages: set[bytes] = set()
    seen_ids: set[str] = set()
    combined: list[Any] = []
    row_key: tuple[str, ...] = ()
    expected_count: int | None = None
    first_last: int | None = None
    for page in range(1, _MAX_PAGES + 1):
        response.raise_for_status()
        if getattr(response, "status_code", 200) == 206:
            raise ValueError("catalog reply is only part of the list")
        payload = response.json(object_pairs_hook=_once) if isinstance(response, httpx.Response) else response.json()
        if page == 1:
            # So that a person can see which lists carry prices that we still read from a page.
            _say_price_fields(urlsplit(url).hostname, tuple(price_fields(payload)))
        target, last = _next_page(url, payload, _http_next_links(response), page)
        if page == 1:
            first_last = last
        elif last != first_last:
            raise ValueError("catalog pagination contract changed between pages")
        counts = [block[k] for block in _blocks(payload) for k in _COUNTS if type(block.get(k)) is int]
        if counts:
            if len(set(counts)) != 1 or counts[0] < 0 or (expected_count is not None and expected_count != counts[0]):
                raise ValueError("catalog row count changed during pagination")
            expected_count = counts[0]
        nested = payload.get("data") if isinstance(payload, dict) else None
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
        if (target_key := _url_key(target)) in seen_urls or page == _MAX_PAGES:
            raise ValueError("catalog pagination loop or page limit exceeded")
        seen_urls.append(target_key)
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
