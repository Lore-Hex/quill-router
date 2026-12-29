"""Publish a real price rise without a person typing it in.

The price gate (scripts/check_price_spike.py) stops every rise of 2x or more,
because a misread price looks the same. Until 2026-12-29 only a person could
let one through, by adding its exact values to a list in that file. That list
grew to 211 entries, each of them a real rise, and a provider whose rise nobody
had entered yet kept its whole price list as it was: four providers were stuck
that way on that day, one of them for 1.8 days, each over a single model.

A rise below MAX_CONFIRMED_RATIO is now confirmed in one of two ways:

* OpenRouter lists the same price for the same provider's route. Its own reader
  took it from the provider, so ours did not misread it. This counts at once.
* The provider's price API (PRICE_FEEDS) has stated the rise in every refresh
  for about three hours, and OpenRouter does not list a lower price for the
  route. A glitch or a price that jumps for one hour is gone by then. This does
  not count for a price read from a web page: a reader that takes the wrong
  column takes it every hour.

Everything else waits for a person as before: larger rises, falls of 100x or
more, two prices that go to 0, and every rise that neither way confirms. The
provider keeps its committed prices meanwhile.

The refresh runs once an hour in a new job, so what it has read so far travels
in a file, beside the quarantine state in the ``price-quarantine`` workflow
artifact, which only workflow runs can write. TR_PRICE_RISES names the
directory: ``pending.json`` is read at the start and replaced at the end, and
``confirmed.json`` tells the workflow's price gate what this run confirmed. A
lost or unreadable file starts the three hours again.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts.check_price_spike import CACHED_SUFFIX, Change, SpikingRoute
from trusted_router.model_aliases import canonical_openrouter_model_id

# Refreshes start about an hour apart, some of them early: the fourth reading.
CONFIRM_AFTER = timedelta(hours=2, minutes=30)
CONFIRM_READINGS = 3
# A price this close to OpenRouter's is the same price, rounded.
SAME_PRICE = Decimal("0.01")
# A pending price that moves this much is another rise, and waits from there.
ANOTHER_RISE = Decimal(2)

# The readers (scripts/pricing/providers) that take every price as a number
# from the provider's own API. A reader of a web page, or one that fills gaps
# from a page, does not belong here.
PRICE_FEEDS = frozenset({
    "abliteration", "aion_labs", "akashml", "baseten", "cerebras", "chutes", "coralbricks", "crusoe", "deepinfra",
    "doubleword", "engy", "friendli", "gmi", "greenference", "grok", "hetzner", "inceptron", "io_net", "jina",
    "lyber", "makora", "morph", "muna", "near_ai", "nebius", "neurometric", "nextbit", "nextbit_eu", "onton",
    "particle", "pearl", "phala", "primalabs", "river", "sail_research", "sambanova", "telnyx", "tinfoil",
    "together", "venice", "wafer", "zero_g",
})

_PLAIN_ROUTE = re.compile(r"(?P<model>\S+) \[(?P<provider>[^:\]]+):[^\]]*\]")


@dataclass(frozen=True)
class Reading:
    """A rise that is not published yet: since when every refresh has read it."""

    old: Decimal
    first: Decimal
    since: datetime
    readings: int


class PriceRises:
    def __init__(self, listed_models: Iterable[object], directory: Path | None, now: datetime) -> None:
        self._listed = _listed_prices(listed_models)
        self._directory = directory
        self._now = now
        self._before = _load(directory / "pending.json") if directory else {}
        self._pending: dict[tuple[str, str], Reading] = {}
        self.confirmed: dict[Change, str] = {}

    @classmethod
    def of_this_run(cls, listed_models: Iterable[object]) -> PriceRises:
        """With the state TR_PRICE_RISES names, at the time the workflow loaded it."""
        directory = os.environ.get("TR_PRICE_RISES", "")
        try:
            now = datetime.fromisoformat(os.environ["TR_PRICE_QUARANTINE_AT"])
        except (KeyError, ValueError):
            now = datetime.now(UTC)
        return cls(listed_models, Path(directory) if directory else None, now if now.tzinfo else datetime.now(UTC))

    def waits(self, slug: str, source: str, route: SpikingRoute) -> SpikingRoute | None:
        """ROUTE with what it waits for added to its reasons, or None when every
        one of its rises is confirmed. SLUG is the reader and SOURCE how it read."""
        if not route.rises:
            return route
        feed = source == "api" and slug in PRICE_FEEDS
        waiting = [why for change in route.rises if (why := self._waits(change, feed))]
        return SpikingRoute(route, (*route.reasons, *waiting), route.rises) if waiting else None

    def _waits(self, change: Change, feed: bool) -> str | None:
        route, dim, old, new = change
        before = self._before.get((route, dim))
        if before is None or before.old != old or not _between(before.first, new, ANOTHER_RISE):
            before = Reading(old, new, self._now, 0)
        reading = Reading(old, before.first, before.since, before.readings + 1)
        self._pending[route, dim] = reading

        listed = self._listed_price(route, dim)
        if listed is not None and abs(listed - new) <= new * SAME_PRICE:
            self.confirmed[change] = "OpenRouter lists the same price"
            return None
        if listed is not None and listed < new:
            return f"waits: OpenRouter lists {dim} {listed}"
        if not feed:
            return "waits for an approval: this price is not read from a price API"
        since = f"its price API has said so since {reading.since:%Y-%m-%dT%H:%MZ} ({reading.readings} readings)"
        if self._now - reading.since >= CONFIRM_AFTER and reading.readings >= CONFIRM_READINGS:
            self.confirmed[change] = since
            return None
        return f"waits about three hours: {since}"

    def _listed_price(self, route: str, dim: str) -> Decimal | None:
        """OpenRouter's rate for a route's own price. It states none for a price
        by prompt length, per image and so on."""
        base = route.removesuffix(CACHED_SUFFIX)
        plain = _PLAIN_ROUTE.fullmatch(base)
        pricing = self._listed.get((plain["model"], plain["provider"])) if plain else None
        return _rate(pricing.get("input_cache_read" if base != route else dim)) if pricing else None

    def record(self) -> None:
        """Write what this run read for the next one, and what it confirmed for
        the workflow's price gate. Without the second the gate stops the run."""
        if self._directory is None:
            return
        self._directory.mkdir(parents=True, exist_ok=True)
        (self._directory / "confirmed.json").write_text(json.dumps(
            [[route, dim, str(old), str(new)] for route, dim, old, new in sorted(self.confirmed)], indent=2) + "\n",
            encoding="utf-8")
        (self._directory / "pending.json").write_text(json.dumps(
            [{"route": route, "dim": dim, "old": str(reading.old), "first": str(reading.first),
              "since": reading.since.isoformat(), "readings": reading.readings}
             for (route, dim), reading in sorted(self._pending.items())], indent=2) + "\n",
            encoding="utf-8")


def _between(first: Decimal, new: Decimal, ratio: Decimal) -> bool:
    return new < first * ratio and first < new * ratio


def _rate(value: object) -> Decimal | None:
    try:
        rate = Decimal(str(value))
    except ArithmeticError:
        return None
    return rate if rate.is_finite() and rate > 0 else None


def _listed_prices(models: Iterable[object]) -> dict[tuple[str, str], dict[str, Any]]:
    """What OpenRouter lists for each model and provider. It lists a provider's
    faster or larger variants as routes of their own: the cheapest is the one
    our routes buy, so a reader that takes a dearer one is not confirmed. A
    price with a discount is not the provider's own, and says nothing."""
    listed: dict[tuple[str, str], dict[str, Any]] = {}
    for model in models:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            continue
        for endpoint in model.get("endpoints") or []:
            pricing = endpoint.get("pricing") if isinstance(endpoint, dict) else None
            if not isinstance(pricing, dict) or pricing.get("discount"):
                continue
            key = (canonical_openrouter_model_id(model["id"]), str(endpoint.get("tr_provider_slug")))
            prompt = _rate(pricing.get("prompt"))
            known = _rate(listed[key].get("prompt")) if key in listed else None
            if prompt is not None and (known is None or prompt < known):
                listed[key] = pricing
    return listed


def _load(path: Path) -> dict[tuple[str, str], Reading]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {(str(item["route"]), str(item["dim"])): Reading(
            Decimal(item["old"]), Decimal(item["first"]), datetime.fromisoformat(item["since"]).astimezone(UTC),
            int(item["readings"])) for item in raw}
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return {}
