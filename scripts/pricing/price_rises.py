"""Publish a real price rise without a person typing it in.

The price gate (scripts/check_price_spike.py) stops every rise of 2x or more,
because a misread price looks the same. Until 2026-12-29 only a person could
let one through, by adding its exact values to a list in that file. That list
grew to over 200 entries, each of them a real rise, and a provider whose rise
nobody had entered yet kept its whole price list as it was: four providers were
stuck that way on that day, one of them for 1.8 days, each over a single model.

A rise below MAX_CONFIRMED_RATIO is now confirmed when the provider's own price
API (PRICE_FEEDS) has stated a rise of 2x or more from the published price in
every refresh for about three hours. A glitch or a price that jumps for one
hour is no rise by then. The latest price is published. The prices read meanwhile
need not be equal: some providers move theirs every hour or two, and waiting for
one exact number held Morph's list all night on 2026-12-30. But the highest has
to be less than 2x the lowest, the change that needs no approval anyway; one
that is further away starts the three hours again. So one wrong reading can
publish only while a real rise is being confirmed, and only below 2x the lowest
price read for it. A lower price of that
provider for the model on OpenRouter stops it, if the refresh got one from there.

A reader of a web page that takes the wrong column takes it every hour. So a
price from a page (PRICE_PAGES) needs a second source in every one of those
refreshes: OpenRouter's price of that provider for the model has to be exactly
the same, and the only one that the refresh got from there. Google's Gemini
Flash models doubled on 2027-01-01, as its pages had announced for weeks, and
two whole lists waited for a person.

Everything else waits for a person as before: a price read from any other web
page, one that depends on
the prompt's length, one that the reader did not just read (kept from the last
refresh, guessed, or filled in from OpenRouter), larger rises, falls of 100x or
more, and two prices that go to 0. The provider keeps its committed prices
meanwhile.

The refresh runs once an hour in a new job, so what it has read so far travels
in a file, beside the quarantine state in the ``price-quarantine`` workflow
artifact, which only workflow runs can write. TR_PRICE_RISES names the
directory: ``pending.json`` is read at the start and replaced at the end, and
``confirmed.json`` tells the workflow's price gate what this run confirmed.
Without that directory nothing is confirmed. A lost, unreadable or old file
starts the three hours again, and so does a refresh that failed: the workflow
saves nothing of it.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from scripts.check_price_spike import (
    CACHED_SUFFIX,
    DEFAULT_SPIKE_RATIO,
    MAX_CONFIRMED_RATIO,
    Change,
    SpikingRoute,
    rise_ratio,
    route_provider,
)
from scripts.pricing.base import ProviderPricingResult
from trusted_router.model_aliases import _OPENROUTER_MODEL_ID_ALIASES, _ROUTER_MODEL_ID_ALIASES

# Refreshes start about an hour apart, some of them early: the fourth reading.
CONFIRM_AFTER = timedelta(hours=2, minutes=30)
# A longer time between two readings means that a refresh in between read none.
MAX_GAP = timedelta(minutes=100)
# Prices read for one rise agree while the highest is less than this many times
# the lowest: the gate's own limit.
AGREE_BELOW = Decimal(DEFAULT_SPIKE_RATIO)
# Prices are read in microdollars per million tokens, and compared per token.
MICRODOLLARS_PER_M = Decimal(10**12)

# The readers (scripts/pricing/providers) that take every token price as a
# number from the provider's own API. A reader of a web page, or one that fills
# in a price from its own source code, does not belong here. One that fills some
# in from a page has to name those models in ProviderPricingResult.page_priced.
PRICE_FEEDS = frozenset({
    "abliteration", "aion_labs", "akashml", "baseten", "cerebras", "chutes", "coralbricks", "crusoe", "deepinfra",
    "doubleword", "engy", "friendli", "gmi", "greenference", "hetzner", "inceptron", "io_net", "jina", "lyber",
    "makora", "morph", "muna", "nebius", "neurometric", "nextbit", "nextbit_eu", "novita", "onton", "particle",
    "pearl", "primalabs", "river", "sail_research", "sambanova", "telnyx", "tinfoil", "together", "venice", "wafer",
    "zero_g",
})

# The readers that take every token price from the provider's own price page.
# One that fills in a price from its own source code does not belong here:
# OpenRouter would confirm an old one.
PRICE_PAGES = frozenset({"gemini", "google_vertex"})

# A route's price and the published one that it rose from.
Rise = tuple[str, str, Decimal]
# The lowest and highest price read for it, since when, and when last.
Readings = tuple[Decimal, Decimal, datetime, datetime]


class PriceRises:
    def __init__(self, listed_models: Iterable[object], directory: Path | None, now: datetime) -> None:
        self._listed = _listed_by_route(listed_models)
        self._directory = directory
        self._now = now
        # What every refresh has read for a rise, up to the last one.
        self._before = _load(directory / "pending.json") if directory else {}
        self._pending: dict[Rise, Readings] = {}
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

    def waits(self, slug: str, result: ProviderPricingResult, route: SpikingRoute) -> SpikingRoute | None:
        """ROUTE with what it waits for added to its reasons, or None when every
        one of its rises is confirmed. SLUG is the reader, RESULT what it just read."""
        if not route.rises or self._directory is None:
            return route
        waiting = {change: self._waits(slug, result, change) for change in route.rises}
        if not any(waiting.values()):
            return None
        said = [f"{dim}{' cached' * name.endswith(CACHED_SUFFIX)} {why or 'needs no approval'}"
                for (name, dim, _, _), why in waiting.items()]
        return SpikingRoute(route, (*route.reasons, *said), route.rises)

    def _waits(self, slug: str, result: ProviderPricingResult, change: Change) -> str | None:
        route, dim, old, new = change
        rise = route, dim, old
        base = route.removesuffix(CACHED_SUFFIX)
        model_id = base.partition(" [")[0]
        dim = "input_cache_read" if base != route else dim
        listed = self._listed.get((_model(model_id), route_provider(base), dim), set())
        rates = sorted({rate for rate, _ in listed})
        if slug not in PRICE_FEEDS | PRICE_PAGES or _just_read(result, model_id).get(dim) != new:
            return "waits for an approval: no price API confirms it"
        if slug in PRICE_PAGES and listed != {(new, True)}:
            return f"waits for an approval: OpenRouter lists {' and '.join(map(str, rates)) or 'no price'}"
        if rates and rates[0] < new:
            return f"waits for an approval: OpenRouter lists {rates[0]}"

        lowest, highest, since, last = self._before.get(rise, (new, new, self._now, self._now))
        lowest, highest = min(lowest, new), max(highest, new)
        if not timedelta(0) <= self._now - last <= MAX_GAP or highest >= AGREE_BELOW * lowest:
            lowest, highest, since = new, new, self._now
        self._pending[rise] = lowest, highest, since, self._now
        said = f"its price {'API has' if slug in PRICE_FEEDS else 'page and OpenRouter have'} said so since {since:%Y-%m-%dT%H:%MZ}"
        if lowest != highest:
            said += f", from {lowest} to {highest}"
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
        confirmed = [[str(part) for part in change] for change in sorted(self.confirmed)]
        pending = [[route, dim, str(old), str(lowest), str(highest), since.isoformat(), last.isoformat()]
                   for (route, dim, old), (lowest, highest, since, last) in sorted(self._pending.items())]
        for name, rows in (("confirmed.json", confirmed), ("pending.json", pending)):
            (self._directory / name).write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


def _just_read(result: ProviderPricingResult, model_id: str) -> dict[str, Decimal]:
    """The rates per token that the provider just stated for a model."""
    price = result.prices.get(model_id)
    if (result.source != "api" or model_id in result.price_holds or model_id in result.page_priced
            or price is None or len(price.tiers) != 1):
        return {}
    tier = price.tiers[0]
    rates = {"prompt": tier.prompt_micro_per_m, "completion": tier.completion_micro_per_m,
             "input_cache_read": tier.prompt_cached_micro_per_m}
    return {dim: rate / MICRODOLLARS_PER_M for dim, rate in rates.items() if rate is not None}


def _spelled(model_id: str) -> str:
    """A model's name without its publisher, which has several names too, and separators."""
    return re.sub(r"[^a-z0-9]", "", model_id.rpartition("/")[2].lower())


_ALIASES = {_spelled(alias): _spelled(model_id)
            for table in (_OPENROUTER_MODEL_ID_ALIASES, _ROUTER_MODEL_ID_ALIASES) for alias, model_id in table.items()}


def _model(model_id: str) -> str:
    """One name for those that we, the provider and OpenRouter have for a model."""
    name = _spelled(model_id)
    return _ALIASES.get(name, name)


def _listed_rates(pricing: object, plain: bool) -> Iterator[tuple[str, Decimal, bool]]:
    """Every rate in OpenRouter's price of an endpoint: of any length, discount
    and override. Those within another one are not PLAIN: they have a condition."""
    if isinstance(pricing, list):
        for part in pricing:
            yield from _listed_rates(part, False)
    for name, value in pricing.items() if isinstance(pricing, dict) else ():
        if isinstance(value, (dict, list)):
            yield from _listed_rates(value, False)
        elif name in ("prompt", "completion", "input_cache_read"):
            with suppress(ArithmeticError):
                rate = Decimal(str(value))
                if rate.is_finite() and rate >= 0:
                    yield name, rate, plain


def _standard(endpoint: dict[str, object]) -> bool:
    """Whether an endpoint is no region or variant, such as "fireworks/ultrafast",
    and takes prompts as long as its context."""
    tag = endpoint.get("tag")
    return (isinstance(tag, str) and ("/" not in tag or tag == "google-vertex/global")
            and endpoint.get("max_prompt_tokens") in (None, endpoint.get("context_length")))


def _listed_by_route(models: Iterable[object]) -> dict[tuple[str, str | None, str], set[tuple[Decimal, bool]]]:
    """Every rate that OpenRouter lists for a model at a provider, and whether it
    is the standard one. Each can stop a rise, as one that is not for our route
    costs an approval at most. Only the standard one can confirm a rise. (Of
    Google's endpoints the refresh takes one each, never flex or priority.)"""
    listed: dict[tuple[str, str | None, str], set[tuple[Decimal, bool]]] = {}
    for model in models:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            continue
        for endpoint in model.get("endpoints") or []:
            if isinstance(endpoint, dict):
                for dim, rate, plain in _listed_rates(endpoint.get("pricing"), _standard(endpoint)):
                    key = (_model(model["id"]), str(endpoint.get("tr_provider_slug")), dim)
                    listed.setdefault(key, set()).add((rate, plain))
    return listed


def _load(path: Path) -> dict[Rise, Readings]:
    readings: dict[Rise, Readings] = {}
    try:
        for route, dim, old, lowest, highest, since, last in json.loads(path.read_text(encoding="utf-8")):
            rise = str(route), str(dim), Decimal(old)
            low, high, start, end = Decimal(lowest), Decimal(highest), _utc(since), _utc(last)
            # Every price read was a rise that waits here: the gate stops it,
            # and a person need not approve it.
            least, most = (rise_ratio(rise[0], rise[2], price) for price in (low, high))
            if not (least >= DEFAULT_SPIKE_RATIO and most < MAX_CONFIRMED_RATIO and low <= high and start <= end):
                return {}
            readings[rise] = low, high, start, end
    except (OSError, ValueError, TypeError, ArithmeticError):
        return {}
    return readings


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)
