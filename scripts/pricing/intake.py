"""Inventory and exact upstream rates. Discovery alone never qualifies an endpoint."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import fetch_html, fetch_json

Row = dict[str, Any]
HEABSY = "https://heabsy.com/models"
LEBREL = "https://lebrel.ai/pricing"
OU = "https://api.openuncensored.com/v1/models"
CATALOGS = {
    "heabsy": "https://api.heabsy.com/v1/models",
    "refuseless": "https://api.refuseless.com/v1/models",
    "openuncensored": OU,
    "lebrel": "https://attested.lebrel.ai/v1/models",
}
EDITION = "lebrel/deepseek-v4.1-flash-uncensored"


@dataclass(frozen=True)
class Rates:
    """Exact micro-USD per million tokens."""

    prompt: int
    cached: int
    completion: int


@dataclass(frozen=True)
class Candidate:
    native_id: str
    source: str
    rates: Rates | None = None
    hold: str = "review-required"


def _micro(value: object) -> int:
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,6})?", str(value)):
        raise ValueError("invalid USD/M amount")
    return int(Decimal(str(value)) * 1_000_000)


def _rates(prompt: object, cached: object, output: object) -> Rates:
    rates = Rates(_micro(prompt), _micro(cached), _micro(output))
    if not rates.prompt or not rates.completion or rates.cached > rates.prompt:
        raise ValueError("inconsistent rates")
    return rates


def _money(value: str) -> str:
    if not value.startswith("$"):
        raise ValueError("expected dollar price")
    return value[1:]


def _rows(payload: Any) -> list[Row]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        raise ValueError("empty inventory")
    seen: set[str] = set()
    for row in data:
        key = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,190}", key)
                or ".." in key or key in seen or row.get("object") != "model"):
            raise ValueError("ambiguous model identity")
        seen.add(key)
    return data


def _refuseless(rows: list[Row]) -> Iterator[Candidate]:
    for row in rows:
        pricing = row.get("pricing")
        if not isinstance(pricing, dict) or set(pricing) != {
            "currency", "input_per_m", "cached_input_per_m", "output_per_m",
        } or pricing["currency"] != "USD" or row.get("owned_by") != "refuseless":
            yield Candidate(row["id"], CATALOGS["refuseless"], hold="unknown-tariff")
            continue
        hold = "overflow-review" if row.get("abliterated") is True else "third-party"
        yield Candidate(row["id"], CATALOGS["refuseless"],
                        _rates(pricing["input_per_m"], pricing["cached_input_per_m"],
                               pricing["output_per_m"]), hold)


def _heabsy_table(html: str) -> dict[str, Candidate]:
    page = BeautifulSoup(html, "html.parser")
    tables = [t for t in page.select("table") if t.find("thead")
              and t.thead.get_text(" ", strip=True) ==
              "Model Served by ZDR Context Input Cached Output Limit Capabilities"]
    if len(tables) != 1 or "per million tokens" not in page.get_text(" ", strip=True):
        raise ValueError("unrecognized price table")
    result = {}
    for tr in tables[0].select("tr"):
        cells = tr.find_all("td", recursive=False)
        if not cells:
            continue
        link = cells[0].select_one('a[href^="/models/"]')
        if len(cells) != 9 or not link:
            raise ValueError("invalid model row")
        native = link["href"].removeprefix("/models/")
        if native in result:
            raise ValueError("duplicate model rate")
        values = [cell.get_text(" ", strip=True) for cell in cells]
        rates = _rates(*(_money(v) for v in values[4:7]))
        hold = "review-required" if values[1] == "Heabsy · EEA" else "third-party"
        result[native] = Candidate(native, HEABSY, rates, hold)
    return result


def _published(rows: list[Row], rates: dict[str, Candidate], source: str) -> Iterator[Candidate]:
    if not rates:
        raise ValueError("no price rows")
    for row in rows:
        native = row["id"]
        # Do not hide a new API tariff behind a previously reviewed HTML price.
        if {"pricing", "prices", "price"} & row.keys():
            yield Candidate(native, source, hold="new-api-tariff")
        else:
            yield rates.get(native, Candidate(native, source, hold="no-exact-price"))


def _heabsy(rows: list[Row]) -> Iterator[Candidate]:
    return _published(rows, _heabsy_table(fetch_html(HEABSY)), HEABSY)


def _own_gpu(row: Row) -> Row | None:
    providers = [p for p in row["providers"] if p.get("name") == "openuncensored"]
    if len(providers) != 1 or row.get("available") is not True:
        return None
    provider = providers[0]
    if provider.get("configured") is not True or provider.get("status") != "online":
        return None
    return provider


def _openuncensored(rows: list[Row]) -> Iterator[Candidate]:
    for row in rows:
        native = row["id"]
        if not _own_gpu(row) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", native) or row.get("modality") != "text":
            yield Candidate(native, OU, hold="no-direct-chat")
            continue
        # Summary rates describe the cheapest route, not the pinned host.
        url = f"{OU}/{native}"
        detail = fetch_json(url, whole=True, follow_redirects=False)
        provider = _own_gpu(detail)
        if detail.get("id") != native or not provider or provider.get("supports_streaming") is not True:
            yield Candidate(native, url, hold="unconfirmed-host")
            continue
        p = provider.get("pricing")
        if not isinstance(p, dict) or p.get("known") is not True or set(p) != {
            "known", "input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
        }:
            yield Candidate(native, url, hold="unknown-tariff")
            continue
        try:
            rates = _rates(p["input_per_mtok"], p["cache_read_per_mtok"], p["output_per_mtok"])
        except ValueError:
            yield Candidate(native, url, hold="invalid-rate")
            continue
        yield Candidate(native, url, rates)


def _lebrel(rows: list[Row]) -> Iterator[Candidate]:
    page = BeautifulSoup(fetch_html(LEBREL), "html.parser")
    for row in rows:
        native = row["id"]
        if row.get("lebrel", {}).get("kind") != "edition" or row.get("owned_by") != "lebrel":
            yield Candidate(native, CATALOGS["lebrel"], hold="third-party")
            continue
        # The drop price depends on load; list rates are evidence, not a bill.
        card = page.find(string=native)
        tr = card.find_parent("tr") if card else None
        if native != EDITION or not tr or "Online" not in tr.stripped_strings or "Rates per million tokens" not in page.stripped_strings:
            yield Candidate(native, LEBREL, hold="edition-review")
            continue
        notes = []
        for info in tr.find_next_siblings("tr"):
            if info.find("th") or not info.select_one('td[colspan="5"]'):
                break
            notes.append(info.get_text(" ", strip=True))
        prices = re.findall(r"list price: \$([0-9.]+) in, \$([0-9.]+) cached, \$([0-9.]+) out\.",
                            " ".join(notes))
        if len(prices) != 1 or "pricing" in row["lebrel"] or "pricing" in row:
            yield Candidate(native, LEBREL, hold="tariff-review")
            continue
        yield Candidate(native, LEBREL, _rates(*prices[0]), "standard-list-only")


ADAPTERS: dict[str, Callable[[list[Row]], Iterator[Candidate]]] = {
    "heabsy": _heabsy, "refuseless": _refuseless,
    "openuncensored": _openuncensored, "lebrel": _lebrel,
}
