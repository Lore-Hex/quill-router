"""Publish a real price rise without a person typing it in.

The price gate (scripts/check_price_spike.py) stops every rise of 2x or more,
because a misread price looks the same. Until 2026-12-29 only a person could
let one through, by adding its exact values to a list in that file. That list
grew to over 200 entries, each of them a real rise, and a provider whose rise
nobody had entered yet kept its whole price list as it was: four providers were
stuck that way on that day, one of them for 1.8 days, each over a single model.

A rise below MAX_CONFIRMED_RATIO is now confirmed when the provider's own price
API (PRICE_FEEDS) has stated exactly this price in every refresh for about
three hours, and OpenRouter lists no lower price of that provider for the
model. A glitch or a price that jumps for one hour is gone by then.

Everything else waits for a person as before: a price read from a web page (a
reader that takes the wrong column takes it every hour), a price that depends
on the prompt's length, a cached price that the API does not state, larger
rises, falls of 100x or more, and two prices that go to 0. The provider keeps
its committed prices meanwhile.

The refresh runs once an hour in a new job, so what it has read so far travels
in a file, beside the quarantine state in the ``price-quarantine`` workflow
artifact, which only workflow runs can write. TR_PRICE_RISES names the
directory: ``pending.json`` is read at the start and replaced at the end, and
``confirmed.json`` tells the workflow's price gate what this run confirmed.
Without that directory nothing is confirmed. A lost, unreadable or old file
starts the three hours again.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from scripts.check_price_spike import CACHED_SUFFIX, Change, SpikingRoute, route_provider
from trusted_router.model_aliases import canonical_openrouter_model_id, canonical_router_model_id

# Refreshes start about an hour apart, some of them early: the fourth reading.
CONFIRM_AFTER = timedelta(hours=2, minutes=30)
# A longer time between two readings means that a refresh in between read none.
MAX_GAP = timedelta(minutes=100)
# OpenRouter rounds some prices.
ROUNDING = Decimal("0.001")

# The readers (scripts/pricing/providers) that take every token price as a
# number from the provider's own API. A reader of a web page, or one that fills
# in a price from a page or from its own source code, does not belong here.
PRICE_FEEDS = frozenset({
    "abliteration", "aion_labs", "akashml", "baseten", "cerebras", "chutes", "coralbricks", "crusoe", "deepinfra",
    "doubleword", "engy", "friendli", "gmi", "greenference", "hetzner", "inceptron", "io_net", "jina", "lyber",
    "makora", "morph", "muna", "nebius", "neurometric", "nextbit", "nextbit_eu", "onton", "particle", "pearl",
    "primalabs", "river", "sail_research", "sambanova", "telnyx", "tinfoil", "together", "venice", "wafer", "zero_g",
})


class PriceRises:
    def __init__(self, listed_models: Iterable[object], directory: Path | None, now: datetime) -> None:
        self._listed = _lowest_listed(listed_models)
        self._directory = directory
        self._now = now
        # Since when every refresh has read a rise, and when the last one did.
        self._before = _load(directory / "pending.json") if directory else {}
        self._pending: dict[Change, tuple[datetime, datetime]] = {}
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
        if source != "api" or slug not in PRICE_FEEDS:
            waiting = ["waits for an approval: this price is not read from a price API"]
        else:
            waiting = [why for change in route.rises if (why := self._waits(change))]
        return SpikingRoute(route, (*route.reasons, *waiting), route.rises) if waiting else None

    def _waits(self, change: Change) -> str | None:
        since, last = self._before.get(change, (self._now, self._now))
        if not timedelta(0) <= self._now - last <= MAX_GAP:
            since = self._now
        self._pending[change] = since, self._now

        route, dim, _old, new = change
        base = route.removesuffix(CACHED_SUFFIX)
        listed = self._listed.get(
            (_model(base.partition(" [")[0]), route_provider(base), "input_cache_read" if base != route else dim))
        if listed is not None and listed < new * (1 - ROUNDING):
            return f"waits for an approval: OpenRouter lists {dim} {listed}"
        said = f"its price API has said so since {since:%Y-%m-%dT%H:%MZ}"
        if self._now - since < CONFIRM_AFTER:
            return f"waits about three hours: {said}"
        self.confirmed[change] = said
        return None

    def record(self) -> None:
        """Write what this run read for the next one, and what it confirmed for
        the workflow's price gate. Without the second the gate stops the run."""
        if self._directory is None:
            return
        self._directory.mkdir(parents=True, exist_ok=True)
        (self._directory / "confirmed.json").write_text(
            json.dumps([_stated(change) for change in sorted(self.confirmed)], indent=2) + "\n", encoding="utf-8")
        (self._directory / "pending.json").write_text(json.dumps(
            [[*_stated(change), since.isoformat(), last.isoformat()]
             for change, (since, last) in sorted(self._pending.items())], indent=2) + "\n", encoding="utf-8")


def _stated(change: Change) -> list[str]:
    return [str(part) for part in change]


def _model(model_id: str) -> str:
    """One name for the names that we and OpenRouter have for a model."""
    return canonical_router_model_id(canonical_openrouter_model_id(model_id))


def _lowest_listed(models: Iterable[object]) -> dict[tuple[str, str | None, str], Decimal]:
    """The lowest rate that OpenRouter lists for a model at a provider, in any
    region or variant and with any discount. It can only stop a rise, so one
    that is not for our route costs an approval at most."""
    lowest: dict[tuple[str, str | None, str], Decimal] = {}
    for model in models:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            continue
        for endpoint in model.get("endpoints") or []:
            pricing = endpoint.get("pricing") if isinstance(endpoint, dict) else None
            for dim in ("prompt", "completion", "input_cache_read") if isinstance(pricing, dict) else ():
                try:
                    rate = Decimal(str(pricing.get(dim)))
                except ArithmeticError:
                    continue
                key = (_model(model["id"]), str(endpoint.get("tr_provider_slug")), dim)
                if rate.is_finite() and rate >= 0:
                    lowest[key] = min(rate, lowest.get(key, rate))
    return lowest


def _load(path: Path) -> dict[Change, tuple[datetime, datetime]]:
    try:
        return {(str(route), str(dim), Decimal(old), Decimal(new)): (_utc(since), _utc(last))
                for route, dim, old, new, since, last in json.loads(path.read_text(encoding="utf-8"))}
    except (OSError, ValueError, TypeError, ArithmeticError):
        return {}


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)
