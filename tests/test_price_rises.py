"""A real price rise publishes without a person typing it in, a misread one does not.

On 2026-12-29 four providers' whole price lists had been held for up to 1.8
days, each over one model whose price had really gone up 2x or more.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import check_price_spike
from scripts.check_price_spike import SpikingRoute
from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, PriceTier, ProviderPricingResult
from scripts.pricing.price_rises import PRICE_FEEDS, PriceRises

START = datetime(2026, 12, 29, 12, 40, tzinfo=UTC)
MODEL = "z-ai/glm-5.3-flash"
ROUTE = f"{MODEL} [together:together:zai-org/GLM-5.3-Flash]"
CACHED = ROUTE + check_price_spike.CACHED_SUFFIX
OLD, NEW = Decimal("3.1E-8"), Decimal("7.7E-8")


def _listed(*endpoints: dict[str, Any], model: str = MODEL, provider: str = "together", tag: str = "together",
            max_prompt_tokens: int | None = None) -> list[dict[str, Any]]:
    return [{"id": model, "endpoints": [
        {"tr_provider_slug": provider, "tag": tag, "pricing": pricing, "context_length": 1_000_000,
         "max_prompt_tokens": max_prompt_tokens} for pricing in endpoints]}]


def _spike(new: Decimal = NEW, *, route: str = ROUTE, dim: str = "prompt", old: Decimal = OLD) -> SpikingRoute:
    return SpikingRoute(route, ("reason",), ((route, dim, old, new),))


def _read(price: ModelPrice, *, slug: str = "together", source: str = "api", model: str = MODEL,
          **result: Any) -> ProviderPricingResult:
    return ProviderPricingResult(slug=slug, source=source, prices={model: price}, **result)


def _micro(price: Decimal) -> int:
    return int(price * 10**12)


def _refreshes(directory: Path | None, prices: list[Decimal | None], *, slug: str = "together", source: str = "api",
               listed: list[dict[str, Any]] | None = None, hours: list[float] | None = None) -> list[bool]:
    """Whether each refresh publishes the price it reads (None: no rise), one an hour or at HOURS."""
    published = []
    for hour, price in zip(hours or range(len(prices)), prices, strict=True):
        rises = PriceRises(listed or [], directory, START + timedelta(hours=hour))
        read = _read(ModelPrice(_micro(price), 1), slug=slug.replace("_", "-"), source=source) if price else None
        waiting = read and price and rises.waits(slug, read, _spike(price))
        published.append(price is not None and waiting is None)
        assert set(rises.confirmed) == ({(ROUTE, "prompt", OLD, price)} if published[-1] else set())
        rises.record()
    return published


# --- The provider's price API keeps saying so ---------------------------------

def test_a_price_api_that_repeats_the_rise_for_about_three_hours_confirms_it(tmp_path: Path) -> None:
    assert _refreshes(tmp_path, [NEW] * 5) == [False, False, False, True, True]


def test_a_reader_goes_by_the_name_of_its_module(tmp_path: Path) -> None:
    # What it returns has the provider's name: io-net, aion-labs and so on.
    assert _refreshes(tmp_path, [NEW] * 4, slug="io_net") == [False, False, False, True]


def test_a_price_that_moves_every_few_hours_is_confirmed_at_its_latest(tmp_path: Path) -> None:
    # What Morph charged for one model in the night to 2026-12-30, up from 1E-7.
    night = [Decimal(price) for price in ("2.9E-7", "2.9E-7", "2.73E-7", "2.58E-7", "2.58E-7", "2.43E-7")]
    assert _refreshes(tmp_path, night) == [False, False, False, True, True, True]


@pytest.mark.parametrize(("between", "agrees"), [
    (None, False), (NEW * 2, False), (NEW * Decimal("1.99"), True), (OLD * 2, True), (NEW / 2, False),
])
def test_an_hour_without_a_price_near_the_others_starts_the_wait_again(
    tmp_path: Path, between: Decimal | None, agrees: bool,
) -> None:
    # One that agrees is the fourth reading itself, and is published.
    published = [False] * 3 + [True] * 5 if agrees else [False] * 7 + [True]
    assert _refreshes(tmp_path, [NEW, NEW, NEW, between, NEW, NEW, NEW, NEW]) == published


def test_a_price_cannot_climb_past_the_limit_in_small_steps(tmp_path: Path) -> None:
    # Each step is below 2x, but the third price is not below 2x of the first.
    steps = [NEW, NEW * Decimal("1.5"), NEW * Decimal("2.2")]
    assert _refreshes(tmp_path, [*steps, *steps[-1:] * 3]) == [False] * 5 + [True]


def test_a_refresh_that_failed_or_never_ran_starts_the_wait_again(tmp_path: Path) -> None:
    assert _refreshes(tmp_path / "gap", [NEW] * 6, hours=[0, 1, 3, 4, 5, 6]) == [False] * 5 + [True]
    assert _refreshes(tmp_path / "late", [NEW] * 5, hours=[0, 1.1, 2.6, 2.7, 9]) == [False, False, True, True, False]
    # The limits: 100 minutes between two readings, two and a half hours in all.
    for minutes, published in (([0, 50, 150], True), ([0, 50, 149], False), ([0, 60, 161], False)):
        directory = tmp_path / str(minutes[-1])
        assert _refreshes(directory, [NEW] * 3, hours=[minute / 60 for minute in minutes]) == [False, False, published]
    # Refreshes started by hand do not shorten the wait.
    assert _refreshes(tmp_path / "hand", [NEW] * 4, hours=[0, 0.1, 0.2, 0.3]) == [False] * 4


def test_a_rise_from_another_price_waits_for_itself(tmp_path: Path) -> None:
    assert _refreshes(tmp_path, [NEW] * 3) == [False] * 3
    for hour, old, published in ((3, Decimal("3E-8"), False), (3, OLD, True)):
        waiting = PriceRises([], tmp_path, START + timedelta(hours=hour)).waits(
            "together", _read(ModelPrice(77_000, 1)), SpikingRoute(ROUTE, ("reason",), ((ROUTE, "prompt", old, NEW),)))
        assert (waiting is None) is published


def test_nothing_changes_without_the_state_between_runs() -> None:
    assert _refreshes(None, [NEW] * 5) == [False] * 5
    route = _spike()
    assert PriceRises([], None, START).waits("together", _read(ModelPrice(77_000, 1)), route) is route


@pytest.mark.parametrize("listed", [[], [NEW * 2], [NEW, NEW * 2]])
@pytest.mark.parametrize(("slug", "source"), [
    ("together", "deterministic"), ("together", "self_healed"), ("together", "stale_snapshot"), ("azure", "api"),
    ("phala", "api"), ("near_ai", "api"), ("grok", "api"),
])
def test_time_alone_confirms_no_price_that_a_page_or_our_own_code_states(
    tmp_path: Path, slug: str, source: str, listed: list[Decimal],
) -> None:
    openrouter = _listed(*({"prompt": str(price)} for price in listed))
    assert _refreshes(tmp_path, [NEW] * 8, slug=slug, source=source, listed=openrouter) == [False] * 8
    # Those readings do not count for the API either.
    assert _refreshes(tmp_path, [NEW], hours=[8]) == [False]


@pytest.mark.parametrize(("slug", "source", "published"), [
    ("gemini", "deterministic", True), ("google_vertex", "api", True), ("together", "deterministic", True),
    # A price that a model read from the page, and one that nobody read this time.
    ("gemini", "self_healed", False), ("gemini", "stale_snapshot", False),
])
def test_a_price_page_is_confirmed_by_the_same_price_on_openrouter(
    tmp_path: Path, slug: str, source: str, published: bool,
) -> None:
    same = _listed({"prompt": str(NEW)})
    confirmed = _refreshes(tmp_path, [NEW] * 4, slug=slug, source=source, listed=same)
    assert confirmed == [False, False, False, published]


@pytest.mark.parametrize(("listed", "published"), [
    (_listed({"prompt": str(NEW)}, tag="google-vertex/global"), True),
    (_listed({"prompt": str(NEW), "completion_tiers": [{"completion": "1"}]}), True),  # Of another price.
    # A dearer variant, whose column the reader may have taken, beside the standard one or not.
    (_listed({"prompt": str(NEW)}, tag="together/ultrafast"), False),
    (_listed({"prompt": str(NEW)}) + _listed({"prompt": str(NEW * 2)}, tag="together/fast"), False),
    # The price of long prompts, which the reader may have taken for that of all.
    (_listed({"overrides": [{"min_prompt_tokens": 200_001, "prompt": str(NEW)}]}), False),
    (_listed({"long": {"prompt": str(NEW)}}), False),
    (_listed({"prompt": str(NEW)}, max_prompt_tokens=200_000), False),
    (_listed({"prompt": str(NEW)}, max_prompt_tokens=1_000_000), True),
    (_listed({"prompt": str(NEW), "overrides": [{"min_prompt_tokens": 200_001, "prompt": str(NEW * 2)}]}), False),
])
def test_only_the_standard_price_at_every_length_confirms_a_price_page(
    tmp_path: Path, listed: list[dict[str, Any]], published: bool,
) -> None:
    assert _refreshes(tmp_path, [NEW] * 4, source="deterministic", listed=listed) == [False, False, False, published]


def test_hours_of_the_price_api_do_not_count_for_a_price_page(tmp_path: Path) -> None:
    same = _listed({"prompt": str(NEW)})
    assert _refreshes(tmp_path, [NEW] * 3, listed=same) == [False] * 3
    page = {"source": "deterministic", "listed": same}
    assert _refreshes(tmp_path, [NEW] * 4, hours=[3, 4, 5, 6], **page) == [False, False, False, True]
    assert _refreshes(tmp_path, [NEW] * 4, hours=[7, 8, 9, 10], listed=same) == [False, False, False, True]


def test_openrouter_has_to_confirm_a_price_page_in_every_refresh(tmp_path: Path) -> None:
    for hour, listed in enumerate([NEW, NEW, OLD, NEW, NEW, NEW]):
        openrouter = _listed({"prompt": str(listed)})
        assert _refreshes(tmp_path, [NEW], slug="gemini", source="deterministic", listed=openrouter, hours=[hour]) == [False]
    openrouter = _listed({"prompt": str(NEW)})
    assert _refreshes(tmp_path, [NEW], slug="gemini", source="deterministic", listed=openrouter, hours=[6]) == [True]


def _state(lowest: str = str(NEW), highest: str = str(NEW), *, since: str = "2026-12-29T09:00:00+00:00",
           last: str = "2026-12-29T11:40:00+00:00") -> str:
    return json.dumps([[ROUTE, "prompt", str(OLD), lowest, highest, since, last]])


@pytest.mark.parametrize("lowest", [NEW, OLD * 2])
def test_a_state_like_the_unreadable_ones_below_confirms(tmp_path: Path, lowest: Decimal) -> None:
    (tmp_path / "pending.json").write_text(_state(str(lowest)))
    assert _refreshes(tmp_path, [NEW]) == [True]


@pytest.mark.parametrize("text", [
    "", "{", "[1]", "null", '[["x"]]', _state("NaN"), _state("sNaN", "sNaN"), _state(highest="NaN"), _state("x"),
    _state("0"), _state("-1"), _state(str(NEW * 2)), _state(last="2026-12-30T09:00:00+00:00"), _state(last="x"),
    # Prices that were no rise of 2x, though near this one, and a start after the end.
    _state("5E-8", "5E-8"), _state("6.1E-8"), _state(since="2026-12-29T12:00:00+00:00"),
    # Of the first version, which wanted one exact price.
    json.dumps([[ROUTE, "prompt", str(OLD), str(NEW), "2026-12-29T09:00:00+00:00", "2026-12-29T11:40:00+00:00"]]),
])
def test_an_unreadable_or_impossible_state_starts_the_wait_again(tmp_path: Path, text: str) -> None:
    (tmp_path / "pending.json").write_text(text)
    assert _refreshes(tmp_path, [NEW] * 4) == [False, False, False, True]


@pytest.mark.parametrize(("route", "old", "stored", "read", "confirmed"), [
    (ROUTE, OLD, OLD * 99, OLD * 98, True),
    (ROUTE, OLD, OLD * 100, OLD * 99, False),  # Only a person approves 100x.
    # Up from nothing: 2x of the least charge for cached input, 1E-8.
    (CACHED, Decimal(0), Decimal("2.2E-8"), Decimal("2.5E-8"), True),
    (CACHED, Decimal(0), Decimal("1.5E-8"), Decimal("2.5E-8"), False),
])
def test_a_stored_price_counts_only_if_the_gate_lets_such_a_rise_wait(
    tmp_path: Path, route: str, old: Decimal, stored: Decimal, read: Decimal, confirmed: bool,
) -> None:
    # What the gate itself says of the two prices.
    before = {**_prices("0.0000005"), route: {"prompt": str(old), "completion": "0"}}
    for price, waits in ((stored, confirmed), (read, True)):
        now = {**before, route: {"prompt": str(price), "completion": "0"}}
        assert _rises_of(before, now) == ([(route, "prompt", old, price)] if waits else [])
    (tmp_path / "pending.json").write_text(json.dumps([[
        route, "prompt", str(old), str(stored), str(stored), "2026-12-29T09:00:00+00:00", "2026-12-29T11:40:00+00:00"]]))
    price = (ModelPrice(77_000, 300_000, prompt_cached_micro_per_m=_micro(read)) if route == CACHED
             else ModelPrice(_micro(read), 300_000))
    waiting = PriceRises([], tmp_path, START).waits("together", _read(price), _spike(read, route=route, old=old))
    assert (waiting is None) == confirmed


# --- OpenRouter can only stop a rise ------------------------------------------

@pytest.mark.parametrize(("listed", "published"), [
    ([], True),
    (_listed({"prompt": str(NEW)}), True),
    (_listed({"prompt": "0.0000001"}), True),  # We would charge too little, not too much.
    (_listed({"prompt": "0.00000007699"}), False),
    (_listed({"prompt": str(OLD)}), False),
    (_listed({"prompt": "0"}), False),
    (_listed({"prompt": str(OLD), "discount": 0.5}), False),
    # Its dearer variant, and the price of our route.
    (_listed({"prompt": str(NEW)}, {"prompt": str(OLD)}), False),
    (_listed({"prompt": str(OLD)}, {"prompt": str(NEW)}), False),
    # Nothing about this price.
    (_listed({"prompt": None, "completion": "0"}), True),
    (_listed({"prompt": "-1"}), True),
    (_listed({"prompt": str(OLD)}, provider="deepinfra"), True),
    (_listed({"prompt": str(OLD)}, model="z-ai/glm-5.3"), True),
    ([None, {"id": MODEL}, {"id": MODEL, "endpoints": [None, {"tr_provider_slug": "together"}]}], True),
])
def test_a_lower_price_on_openrouter_stops_the_rise(tmp_path: Path, listed: list[Any], published: bool) -> None:
    assert _refreshes(tmp_path, [NEW] * 4, listed=listed)[-1] is published


@pytest.mark.parametrize(("ours", "theirs"), [
    ("mistralai/mistral-small-3.2-24b-instruct-2506", "mistralai/mistral-small-3.2-24b-instruct"),
    ("deepseek-ai/DeepSeek-V3.2", "deepseek/deepseek-v3.2"),
    ("deepseek/deepseek-v4-1-flash-1214", "deepseek/deepseek-v4.1-flash-1214"),
    ("mistralai/mistral-small-3-2-24b-instruct", "mistralai/mistral-small-3.2-24b-instruct"),
])
def test_openrouters_other_name_for_a_model_counts_too(tmp_path: Path, ours: str, theirs: str) -> None:
    waiting = PriceRises(_listed({"prompt": str(OLD)}, model=theirs), tmp_path, START).waits(
        "together", _read(ModelPrice(77_000, 1), model=ours), _spike(route=f"{ours} [together:together:x]"))
    assert waiting is not None and waiting.reasons == (
        "reason", f"prompt waits for an approval: OpenRouter lists {OLD}")


@pytest.mark.parametrize(("route", "listed"), [
    (_spike(Decimal("3E-7"), dim="completion"), {"completion": "2.9E-7"}),
    (_spike(Decimal("5E-9"), route=CACHED), {"input_cache_read": "4E-9"}),
])
def test_openrouters_output_and_cached_prices_stop_a_rise_too(
    tmp_path: Path, route: SpikingRoute, listed: dict[str, str],
) -> None:
    read = _read(ModelPrice(77_000, 300_000, prompt_cached_micro_per_m=5_000))
    others = {"prompt": "0", "completion": "0", "input_cache_read": "0"}
    unrelated = {dim: rate for dim, rate in others.items() if dim not in listed}
    for pricing, stops in ((listed, True), (unrelated, False),
                           ({"prompt_tiers": [None, unrelated, listed]}, True), ({"completion_tiers": [listed]}, True),
                           ({"overrides": [{"min_prompt_tokens": 128_000, **listed}]}, True)):
        waiting = PriceRises(_listed(pricing), tmp_path, START).waits("together", read, route)
        assert waiting is not None and ("OpenRouter lists" in waiting.reasons[-1]) is stops


def test_a_contradicted_price_waits_the_full_time_once_openrouter_is_silent(tmp_path: Path) -> None:
    lower = _listed({"prompt": str(OLD)})
    assert _refreshes(tmp_path, [NEW] * 4, listed=lower) == [False] * 4
    # One failed lookup there must not publish it.
    assert _refreshes(tmp_path, [NEW] * 4, hours=[4, 5, 6, 7]) == [False, False, False, True]


# --- It has to be the price that the API just stated ---------------------------

def _waits_for_a_person(directory: Path, result: ProviderPricingResult, route: SpikingRoute) -> bool:
    waiting = PriceRises([], directory, START).waits("together", result, route)
    assert waiting is not None
    assert "waits for an approval: no price API" in waiting.reasons[-1] or "waits about three hours" in waiting.reasons[-1]
    return "no price API" in waiting.reasons[-1]


def test_each_rate_is_compared_with_what_the_api_stated_for_it(tmp_path: Path) -> None:
    read = _read(ModelPrice(77_000, 300_000, prompt_cached_micro_per_m=5_000))
    completion, cached = Decimal("3E-7"), Decimal("5E-9")
    for person, route in (
        (False, _spike()), (True, _spike(completion)), (True, _spike(cached)),
        (False, _spike(completion, dim="completion")), (True, _spike(dim="completion")),
        (False, _spike(cached, route=CACHED)), (True, _spike(route=CACHED)),
        # Filled in from OpenRouter, or another route's.
        (True, _spike(route="z-ai/glm-5.3 [together:together:x]")),
    ):
        assert _waits_for_a_person(tmp_path, read, route) is person, route.rises


def test_a_kept_a_missing_and_a_tiered_price_were_not_just_read(tmp_path: Path) -> None:
    flat = ModelPrice(77_000, 1)
    assert _waits_for_a_person(tmp_path, _read(flat, price_holds={MODEL: "kept"}), _spike())
    assert not _waits_for_a_person(tmp_path, _read(flat, price_holds={"z-ai/glm-5.2": "kept"}), _spike())
    # Read from a page this time, by a reader that reads the other models from the API.
    from_page = _read(flat, page_priced=frozenset({MODEL}))
    assert _waits_for_a_person(tmp_path, from_page, _spike())
    waiting = PriceRises(_listed({"prompt": str(NEW)}), tmp_path, START).waits("together", from_page, _spike())
    assert waiting is not None and "its price page and OpenRouter have said so" in waiting.reasons[-1]
    assert not _waits_for_a_person(tmp_path, _read(flat, page_priced=frozenset({"z-ai/glm-5.2"})), _spike())
    assert _waits_for_a_person(tmp_path, _read(flat), _spike(Decimal("7.7E-8"), route=CACHED))
    tiers = ModelPrice(tiers=[PriceTier(200_000, 77_000, 1), PriceTier(None, 154_000, 2)])
    assert _waits_for_a_person(tmp_path, _read(tiers), _spike())


def test_every_rise_of_a_route_has_to_be_confirmed_and_other_failures_never_are(tmp_path: Path) -> None:
    both = SpikingRoute(ROUTE, ("a", "b"), (*_spike().rises, (ROUTE, "completion", Decimal("1E-7"), Decimal("3E-7"))))
    assert _refreshes(tmp_path, [NEW] * 3) == [False] * 3
    rises = PriceRises([], tmp_path, START + timedelta(hours=3))
    read = _read(ModelPrice(77_000, 300_000))
    waiting = rises.waits("together", read, both)
    assert waiting is not None and waiting == ROUTE and waiting.reasons == (
        "a", "b", "prompt needs no approval",
        "completion waits about three hours: its price API has said so since 2026-12-29T15:40Z")
    unknown = SpikingRoute(ROUTE, ("both prompt and completion went to 0",))
    assert rises.waits("together", read, unknown) is unknown


def test_every_price_feed_is_a_reader_that_reads_no_page_or_names_what_it_read_there() -> None:
    providers = Path(refresh.__file__).parent / "providers"
    assert PRICE_FEEDS <= set(refresh.PROVIDER_SLUGS)
    for slug in PRICE_FEEDS:
        tree = ast.parse((providers / f"{slug}.py").read_text())
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
        modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        assert not names & {"fetch_html", "BeautifulSoup", "fetch_with_self_heal"}, slug
        assert not any((module or "").startswith("scripts.pricing.parsers") for module in modules), slug
        named = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)}
        assert "fetch_provider" not in names or "page_priced" in named, slug


# --- The gate ------------------------------------------------------------------

def _prices(prompt: str, completion: str = "0.000001") -> dict[str, dict[str, str]]:
    return {ROUTE: {"prompt": prompt, "completion": completion}}


def test_the_gate_accepts_exactly_the_confirmed_rise() -> None:
    before, after = _prices("0.000000031"), _prices("0.000000077")
    confirmed = {(ROUTE, "prompt", OLD, NEW)}
    assert check_price_spike.check(before, after)[0]
    assert check_price_spike.check(before, after, confirmed=confirmed)[0] == []
    for other in ((ROUTE, "completion", OLD, NEW), (ROUTE, "prompt", OLD, NEW * 2), (ROUTE + "x", "prompt", OLD, NEW),
                  (ROUTE, "prompt", NEW, OLD), (ROUTE, "prompt", Decimal("3E-8"), NEW)):
        assert check_price_spike.check(before, after, confirmed={other})[0]


@pytest.mark.parametrize(("old", "new", "completion"), [
    ("0.00000003", "0.000003", "0.000001"),  # ×100: cents read as dollars.
    ("0.000003", "0.00000003", "0.000001"),  # ÷100
    ("0.000003", "0", "0"),
])
def test_no_confirmation_passes_the_gate_for_a_change_that_a_person_must_see(
    old: str, new: str, completion: str,
) -> None:
    before, after = _prices(old), _prices(new, completion)
    confirmed = {(ROUTE, "prompt", Decimal(old), Decimal(new)), (ROUTE, "completion", Decimal("0.000001"), Decimal(0))}
    failures = check_price_spike.failing_route_reasons(before, after)[ROUTE]
    assert not any(isinstance(failure, check_price_spike.Rise) for failure in failures)
    assert check_price_spike.check(before, after, confirmed=confirmed)[0]


def _rises_of(before: dict[str, dict[str, str]], after: dict[str, dict[str, str]]) -> list[Any]:
    """The changes that a refresh could confirm, each of which the gate then accepts."""
    failures = [line for found in check_price_spike.failing_route_reasons(before, after).values() for line in found]
    changes = [line.change for line in failures if isinstance(line, check_price_spike.Rise)]
    rest = check_price_spike.check(before, after, confirmed=changes)[0]
    assert len(rest) == len(failures) - len(changes) and set(rest) <= set(failures)
    return changes


def test_only_the_one_price_that_a_route_states_can_be_confirmed() -> None:
    flat, risen = _prices("0.00000014"), _prices("0.0000003")
    first, long = f"{ROUTE} tier[max=199999]", f"{ROUTE} tier[uncapped]"
    tiers = {first: _prices("0.00000014")[ROUTE], long: _prices("0.0000003")[ROUTE]}
    dearer = {first: _prices("0.0000003")[ROUTE], long: _prices("0.0000009")[ROUTE]}
    assert _rises_of(flat, risen) == [(ROUTE, "prompt", Decimal("1.4E-7"), Decimal("3E-7"))]
    # OpenRouter's price and our reading say nothing about the prompt's length.
    for before, after in ((flat, {**flat, **tiers}), ({**flat, **tiers}, {**risen, **dearer}), ({**flat, **tiers}, risen)):
        assert check_price_spike.check(before, after)[0] and _rises_of(before, after) == []


def test_a_price_per_request_is_not_confirmed_as_one_per_token() -> None:
    for name in ("fixed_request_price_microdollars", "prices.sizes[0]"):
        before, after = ({f"{ROUTE} {name}": {"prompt": rate, "completion": "0"}} for rate in ("0.000001", "0.000003"))
        assert check_price_spike.check(before, after)[0] and _rises_of(before, after) == []


def test_a_cached_price_that_the_provider_stopped_stating_is_not_confirmed() -> None:
    before = {**_prices("0.0000005"), CACHED: {"prompt": "0.0000001", "completion": "0"}}
    stated = {**before, CACHED: {"prompt": "0.0000005", "completion": "0"}}
    assert _rises_of(before, stated) == [(CACHED, "prompt", Decimal("1E-7"), Decimal("5E-7"))]
    # The whole input price is our guess then.
    unstated = _prices("0.0000005")
    assert check_price_spike.check(before, unstated)[0] and _rises_of(before, unstated) == []


@pytest.mark.parametrize(("text", "status"), [
    (None, 1), ("[]", 1), (json.dumps([[ROUTE, "prompt", "3.1E-8", "7.7E-8"]]), 0), ("{", 2), ("[1]", 2),
    ('[["a", "prompt", "x", "1"]]', 2),
])
def test_the_gate_reads_the_confirmed_rises_from_a_file(tmp_path: Path, text: str | None, status: int) -> None:
    for name, prompt in (("before", "0.000000031"), ("after", "0.000000077")):
        (tmp_path / name).write_text(json.dumps({"models": [{
            "id": MODEL, "pricing": {"prompt": prompt, "completion": "0.000001"}, "endpoints": [{
                "tr_provider_slug": "together", "tag": "together", "model_id": "zai-org/GLM-5.3-Flash",
                "pricing": {"prompt": prompt, "completion": "0.000001"}}]}]}))
    confirmed = tmp_path / "confirmed.json"
    if text is not None:
        confirmed.write_text(text)
    assert check_price_spike.main([str(tmp_path / "before"), str(tmp_path / "after"),
                                   "--confirmed-rises", str(confirmed)]) == status


def test_the_gate_accepts_a_cached_rise_that_both_files_state_like_the_workflow_runs_it(tmp_path: Path) -> None:
    # It is checked once, on the manifest's route.
    for name, cached in (("before", 31_000), ("after", 77_000)):
        rates = {"prompt": "0.000001", "completion": "0.000001", "input_cache_read": str(Decimal(cached) / 10**12)}
        (tmp_path / name).write_text(json.dumps({"models": [{"id": MODEL, "pricing": rates, "endpoints": [{
            "tr_provider_slug": "together", "tag": "together", "model_id": "zai-org/GLM-5.3-Flash", "pricing": rates}]}]}))
        (tmp_path / f"{name}-manifests").mkdir()
        (tmp_path / f"{name}-manifests/together.json").write_text(json.dumps({"provider": "together", "models": [{
            "id": MODEL, "upstream_id": "zai-org/GLM-5.3-Flash", "input_token_price_per_m": 1_000_000,
            "output_token_price_per_m": 1_000_000, "cached_input_token_price_per_m": cached}]}))
    gate = [str(tmp_path / "before"), str(tmp_path / "after"),
            "--before-provider-manifests", str(tmp_path / "before-manifests"),
            "--after-provider-manifests", str(tmp_path / "after-manifests")]
    assert check_price_spike.main(gate) == 1
    for new, status in ((NEW, 0), (NEW * 2, 1)):
        (tmp_path / "confirmed.json").write_text(json.dumps([[CACHED, "prompt", str(OLD), str(new)]]))
        assert check_price_spike.main([*gate, "--confirmed-rises", str(tmp_path / "confirmed.json")]) == status


# --- The refresh, run by run ---------------------------------------------------

@pytest.fixture
def together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A refresh of two providers whose published files, state and clock carry on."""
    data = tmp_path / "data"
    manifests, parsers = data / "provider_models", tmp_path / "parsers"
    manifests.mkdir(parents=True)
    parsers.mkdir()
    snapshot = data / "openrouter_snapshot.json"
    models = {MODEL: ("together", "0.000000031"), "z-ai/glm-5.2": ("together", "0.000001"),
              "x-ai/grok-next": ("grok", "0.000003")}
    snapshot.write_text(json.dumps({"models": [
        {"id": model, "pricing": (pricing := {"prompt": prompt, "completion": "0.000004"}),
         "endpoints": [{"tr_provider_slug": slug, "model_id": model, "pricing": dict(pricing)}]}
        for model, (slug, prompt) in models.items()]}))
    (manifests / "grok.json").write_text(json.dumps({"provider": "grok", "models": [
        {"id": "x-ai/grok-next", "input_token_price_per_m": 3_000_000, "output_token_price_per_m": 4_000_000}]}))
    monkeypatch.setattr(refresh, "SNAPSHOT_PATH", snapshot)
    monkeypatch.setattr(refresh, "PROVIDER_MANIFEST_DIR", manifests)
    monkeypatch.setattr(refresh, "PARSERS_DIR", parsers)
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", ("together", "grok"))
    monkeypatch.setattr(refresh, "_import_provider", lambda _slug: SimpleNamespace())
    monkeypatch.setattr(refresh, "_read_existing_snapshot", lambda: json.loads(snapshot.read_text()))
    monkeypatch.setattr(refresh, "_new_parser_requirements", lambda *_args: {})
    monkeypatch.setattr(refresh, "configure_runtime_required_models", lambda _requirements: None)
    monkeypatch.setenv("TR_PRICE_RISES", str(tmp_path / "rises"))
    run = SimpleNamespace(hour=0, listed={}, before=tmp_path / "before.json")

    def openrouter() -> dict[str, Any]:
        return {"models": [
            {"id": model, "endpoints": [{"tr_provider_slug": slug, "model_id": model,
                                         **({"pricing": run.listed[model]} if model in run.listed else {})}]}
            for model, (slug, _) in models.items()]}

    monkeypatch.setattr(refresh, "build_openrouter_snapshot", openrouter)

    def refreshed(flash: int, glm: int) -> dict[str, str]:
        """One hourly refresh and the workflow's gate after it: the published prompt prices."""
        run.before.write_text(snapshot.read_text())
        monkeypatch.setenv("TR_PRICE_QUARANTINE_AT", (START + timedelta(hours=run.hour)).isoformat())
        run.hour += 1
        monkeypatch.setattr(refresh, "_fetch_all_providers", lambda: ({
            "together": ProviderPricingResult(slug="together", source="api", prices={
                MODEL: ModelPrice(flash, 4_000_000), "z-ai/glm-5.2": ModelPrice(glm, 4_000_000)}),
            "grok": ProviderPricingResult(slug="grok", source="api", prices={
                "x-ai/grok-next": ModelPrice(3_000_000, 4_000_000)}),
        }, []))
        assert refresh.main([]) == 0
        gate = [str(run.before), str(snapshot)]
        assert check_price_spike.main([*gate, "--confirmed-rises", str(tmp_path / "rises/confirmed.json")]) == 0
        run.passes_without_confirmation = check_price_spike.main(gate) == 0
        return {row["id"]: row["endpoints"][0]["pricing"]["prompt"] for row in json.loads(snapshot.read_text())["models"]}

    run.refreshed = refreshed
    return run


def test_a_held_provider_publishes_its_whole_list_once_the_rise_has_lasted(
    together: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    for hour in range(3):
        prices = together.refreshed(77_000, 1_100_000 + hour)
        assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000031", "0.000001")
        out = capsys.readouterr().out
        assert "waits about three hours: its price API has said so since 2026-12-29T12:40Z" in out
        assert "Price rises confirmed" not in out
        assert together.passes_without_confirmation
    prices = together.refreshed(77_000, 1_200_000)
    assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000077", "0.0000012")
    # Only the confirmation let it through, and the run says so.
    assert not together.passes_without_confirmation
    out = capsys.readouterr().out
    assert refresh.HELD_FOR_REVIEW_HEADING not in out
    assert ("Price rises confirmed without an approval (scripts/pricing/price_rises.py):\n"
            f"  {MODEL} [together::{MODEL}] prompt: 3.1E-8 → 7.7E-8; "
            "its price API has said so since 2026-12-29T12:40Z\n") in out
    # It is the published price now, and nothing waits.
    assert together.refreshed(77_000, 1_200_000)[MODEL] == "0.000000077"
    assert together.passes_without_confirmation


def test_a_moving_price_publishes_what_the_last_refresh_read(
    together: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    for flash in (77_000, 80_000, 74_000):
        assert together.refreshed(flash, 1_100_000)[MODEL] == "0.000000031"
    assert "said so since 2026-12-29T12:40Z, from 7.4E-8 to 8E-8" in capsys.readouterr().out
    prices = together.refreshed(79_000, 1_100_000)
    assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000079", "0.0000011")
    assert not together.passes_without_confirmation


def test_a_price_that_openrouter_contradicts_stays_held(
    together: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    together.listed[MODEL] = {"prompt": "0.000000031", "completion": "0.000004"}
    for _ in range(5):
        assert together.refreshed(77_000, 1_100_000)[MODEL] == "0.000000031"
    assert "prompt waits for an approval: OpenRouter lists 3.1E-8" in capsys.readouterr().out
    # From here on nothing speaks against it.
    del together.listed[MODEL]
    assert [together.refreshed(77_000, 1_100_000)[MODEL] for _ in range(4)] == ["0.000000031"] * 3 + ["0.000000077"]


def test_one_confirmed_rise_does_not_publish_a_list_with_another(
    together: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    # The other one is new in the fourth hour.
    for glm in (1_100_000, 1_100_000, 1_100_000, 3_000_000):
        prices = together.refreshed(77_000, glm)
    assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000031", "0.000001")
    out = capsys.readouterr().out
    assert "Price rises confirmed" not in out and refresh.HELD_FOR_REVIEW_HEADING in out
