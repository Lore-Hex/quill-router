"""Inventory and exact upstream rates. Discovery alone never qualifies an endpoint."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import fetch_html, fetch_json
from trusted_router.provider_contracts import OPEN_CHAT_RELAYS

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
    name: str = ""
    relay: str = ""
    context: int | None = None
    output: int | None = None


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
        # A promotion includes the inactive regular schedule alongside the
        # current top-level tariff. Never substitute the regular rate.
        if (isinstance(pricing, dict) and pricing.get("discounted") is True
                and isinstance(pricing.get("regular"), dict)
                and set(pricing["regular"]) == {"input_per_m", "cached_input_per_m", "output_per_m"}):
            pricing = {k: v for k, v in pricing.items() if k not in {"regular", "discounted"}}
        if not isinstance(pricing, dict) or set(pricing) != {
            "currency", "input_per_m", "cached_input_per_m", "output_per_m",
        } or pricing["currency"] != "USD" or row.get("owned_by") != "refuseless":
            yield Candidate(row["id"], CATALOGS["refuseless"], hold="unknown-tariff")
            continue
        try:
            rates = _rates(pricing["input_per_m"], pricing["cached_input_per_m"], pricing["output_per_m"])
        except ValueError:
            yield Candidate(row["id"], CATALOGS["refuseless"], hold="invalid-rate")
            continue
        hold = "overflow-review" if row.get("abliterated") is True else "third-party"
        yield Candidate(row["id"], CATALOGS["refuseless"], rates, hold)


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
        try:
            rates = _rates(*(_money(v) for v in values[4:7]))
        except ValueError:
            result[native] = Candidate(native, HEABSY, hold="invalid-rate")
            continue
        hold = "review-required" if values[1] == "Heabsy · EEA" else "third-party"
        label = link.find("span")
        result[native] = Candidate(native, HEABSY, rates, hold, name=label.get_text(strip=True) if label else "")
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


def _online_host(row: Row, name: str) -> Row | None:
    providers = [p for p in row["providers"] if p.get("name") == name]
    if len(providers) != 1 or row.get("available") is not True:
        return None
    provider = providers[0]
    if provider.get("configured") is not True or provider.get("status") != "online":
        return None
    return provider


def _ou_candidate(row: Row, url: str, hosts: tuple[str, ...]) -> Candidate:
    native = row["id"]
    reason = "unconfirmed-host"
    for host in hosts:
        provider = _online_host(row, host)
        if not provider or provider.get("supports_streaming") is not True:
            continue
        p = provider.get("pricing")
        if not isinstance(p, dict) or p.get("known") is not True or set(p) != {
            "known", "input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
        }:
            reason = "unknown-tariff"
            continue
        try:
            rates = _rates(p["input_per_mtok"], p["cache_read_per_mtok"], p["output_per_mtok"])
        except ValueError:
            reason = "invalid-rate"
            continue
        return Candidate(native, url, rates, relay="" if host == "openuncensored" else host)
    return Candidate(native, url, hold=reason)


def _openuncensored(rows: list[Row]) -> Iterator[Candidate]:
    for row in rows:
        native = row["id"]
        # A direct listing never fails over to a partner, even when offline.
        direct = any(p.get("name") == "openuncensored" for p in row["providers"])
        hosts = tuple(h for h in (("openuncensored",) if direct else OPEN_CHAT_RELAYS)
                      if _online_host(row, h))
        if not hosts or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", native) or ".." in native or row.get("modality") != "text":
            yield Candidate(native, OU, hold="no-direct-chat")
            continue
        # Summary rates describe the cheapest route, not the pinned host.
        url = f"{OU}/{native}"
        detail = fetch_json(url, whole=True, follow_redirects=False)
        if detail.get("id") != native or any(
            detail.get(k) != row[k] for k in ("base_model", "context_length") if k in row
        ):
            yield Candidate(native, url, hold="unconfirmed-host")
            continue
        yield _ou_candidate(detail, url, hosts)


def _lebrel_cards(page: BeautifulSoup) -> dict[str, Row]:
    # Only decode the public pricing page's serialized catalog. No script execution.
    cards: dict[str, Row] = {}
    for script in page.find_all("script"):
        body = script.string or ""
        if "initialCatalog" not in body or ".rsc.push(" not in body:
            continue
        payload, _ = json.JSONDecoder().raw_decode(body.split(".rsc.push(", 1)[1])
        record = json.loads(payload.split(":", 1)[1])
        catalog = record[3]["children"][3]["initialCatalog"]
        if catalog["trafficOpen"] is not True:
            raise ValueError("Lebrel traffic closed")
        for card in [*catalog["editions"], *catalog["routes"]]:
            if card["modelId"] in cards:
                raise ValueError("duplicate Lebrel price")
            cards[card["modelId"]] = card
    return cards


def _lebrel_flat(card: Row) -> Rates | None:
    p = card.get("pricing") or {}
    if (card.get("availability") != "online" or card.get("selectable") is not True
            or p.get("currencyUnit") != "microusd" or p.get("tokenDenominator") != 1_000_000
            or "peakSchedule" in p):
        return None
    fields = ("input", "cachedInput", "output")
    values = [p.get(f + "MicrousdPerMillionTokens") for f in fields]
    long = [p.get("long" + f[0].upper() + f[1:] + "MicrousdPerMillionTokens") for f in fields]
    if (any(type(n) is not int for n in values + long) or values != long
            or not 0 <= values[1] <= values[0] or min(values[0], values[2]) <= 0):
        return None
    return Rates(*values)


def lebrel_receipt(native: str) -> tuple[str, str]:
    """The primary serving pair checked by the gateway, not a suffix guess."""
    if native == "deepseek/deepseek-v4.1-flash":
        return "alibaba/model-studio", "deepseek-v4.1-flash-1214"
    if native == "z-ai/glm-5.3-flash":
        return "zai/api-flash", "glm-5.3-flash"
    lab, _, name = native.partition("/")
    if lab in {"qwen", "moonshotai", "z-ai"} and name:
        return "alibaba/model-studio", name
    return "", native


def _lebrel_route(row: Row, card: Row) -> Candidate:
    native = row["id"]
    pair = lebrel_receipt(native)
    primary = card.get("upstream") or {}
    upstreams = row["lebrel"].get("upstreams") or []
    if (not pair[0] or not isinstance(primary, dict)
            or (primary.get("name"), primary.get("model")) != pair
            or not any(isinstance(u, dict) and (u.get("name"), u.get("model")) == pair for u in upstreams)):
        return Candidate(native, LEBREL, hold="unconfirmed-host")
    api = row.get("lebrel", {}).get("pricing") or {}
    rates = _lebrel_flat(card)
    prefix = ("input", "cached_input", "output")
    fields = {f + "_microusd_per_million_tokens" for f in prefix}
    if (rates is None or set(api) != fields | {"reservation_bps", "version", "effective_at", "fee_bps"}
            or api["version"] != "router-v3" or card["pricing"]["version"] != api["version"]
            or not all(type(api[k]) is int for k in fields)
            or rates != Rates(*(api[f + "_microusd_per_million_tokens"] for f in prefix))):
        return Candidate(native, LEBREL, hold="tariff-review")
    limits = card["context"]
    return Candidate(native, LEBREL, rates, "router-list", card["displayName"],
                     context=limits["servedMaxTokens"], output=limits["servedOutputTokens"])


def _lebrel(rows: list[Row]) -> Iterator[Candidate]:
    page = BeautifulSoup(fetch_html(LEBREL), "html.parser")
    cards = _lebrel_cards(page)
    for row in rows:
        native = row["id"]
        evidence = cards.get(native, {})
        if row.get("owned_by") == "lebrel-router":
            yield _lebrel_route(row, evidence)
            continue
        if row.get("lebrel", {}).get("kind") != "edition" or row.get("owned_by") != "lebrel":
            yield Candidate(native, CATALOGS["lebrel"], hold="third-party")
            continue
        # The drop price depends on load; list rates are evidence, not a bill.
        card = page.find(string=native)
        tr = card.find_parent("tr") if card else None
        if not tr or "Online" not in tr.stripped_strings or "Rates per million tokens" not in page.stripped_strings:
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
        rates = _rates(*prices[0])
        if (evidence and rates != _lebrel_flat(evidence)) or (not evidence and native != EDITION):
            yield Candidate(native, LEBREL, hold="tariff-review")
            continue
        limits = evidence.get("context", {})
        yield Candidate(native, LEBREL, rates, "standard-list-only", evidence.get("displayName", ""),
                        context=limits.get("servedMaxTokens"), output=limits.get("servedOutputTokens"))


ADAPTERS: dict[str, Callable[[list[Row]], Iterator[Candidate]]] = {
    "heabsy": _heabsy, "refuseless": _refuseless,
    "openuncensored": _openuncensored, "lebrel": _lebrel,
}
