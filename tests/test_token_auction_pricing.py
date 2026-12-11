"""Token auction money: every integer result checked against exact fractions."""

from __future__ import annotations

from fractions import Fraction
from itertools import repeat
from math import ceil, floor

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trusted_router.token_auction.clearing import Ask, Bid, clear
from trusted_router.token_auction.lifecycle import MAX_ORDER_REQUESTS
from trusted_router.token_auction.pricing import (
    BASIS_POINTS,
    MAX_CHARGE_MICRODOLLARS,
    MAX_HOLD_MICRODOLLARS,
    MAX_INDEX_LEVEL,
    MAX_PERCENT_BPS,
    MAX_PRICE,
    MAX_WEIGHTED_TOKENS,
    TOKENS_PER_BILLION,
    order_hold_microdollars,
    pegged_bid_limit,
    percent_of_index_bps,
    price_at,
    request_hold_microdollars,
    split_fee,
    usage_cost_microdollars,
    weighted_tokens,
)

# The index quotes a token as 80% cached, 17% uncached input, 3% output; a
# weighted token is 1 / 10 / 40 of those. Written out here, not imported, so a
# changed constant has to be changed in two places on purpose.
WEIGHTED_PER_TOKEN = Fraction(80 * 1 + 17 * 10 + 3 * 40, 100)

INDEX_LEVELS = st.integers(1_000, 5_000_000_000)  # $0.001 to $5,000 per billion tokens
PERCENTS = st.integers(1, 20_000)
PRICES = st.integers(1, 2_000_000_000)
TOKENS = st.integers(0, 50_000_000)


def test_a_weighted_token_is_one_cached_ten_input_forty_output() -> None:
    assert weighted_tokens(input_tokens=1, output_tokens=0) == 10
    assert weighted_tokens(input_tokens=0, output_tokens=1) == 40
    assert weighted_tokens(input_tokens=0, output_tokens=0, cached_tokens=1) == 1
    assert WEIGHTED_PER_TOKEN == Fraction(37, 10)


def test_the_index_mix_costs_the_index_at_one_hundred_percent() -> None:
    """A billion tokens in the index's own mix, bought at 100% of a $133 index,
    cost $133 less the peg's rounding: within four millionths of a dollar, and
    never more."""
    price = price_at(133_000_000, BASIS_POINTS)

    cost = usage_cost_microdollars(
        price, cached_tokens=800_000_000, input_tokens=170_000_000, output_tokens=30_000_000
    )

    assert price == 35_945_945
    assert cost == pytest.approx(133_000_000, abs=4)
    assert cost <= 133_000_000


def test_the_rate_card_falls_out_of_the_price() -> None:
    price = price_at(133_000_000, BASIS_POINTS)

    million = 1_000_000
    assert usage_cost_microdollars(price, input_tokens=million, output_tokens=0) == 359_459
    assert usage_cost_microdollars(price, input_tokens=0, output_tokens=million) == 1_437_838
    assert usage_cost_microdollars(price, input_tokens=0, output_tokens=0, cached_tokens=million) == 35_946


@given(INDEX_LEVELS, PERCENTS)
def test_a_pegged_price_is_the_exact_fraction_rounded_down(index_level: int, percent: int) -> None:
    exact = Fraction(index_level * percent, BASIS_POINTS) / WEIGHTED_PER_TOKEN

    assert price_at(index_level, percent) == max(1, floor(exact))


def test_a_bid_can_be_pegged_above_one_hundred_percent_of_the_index() -> None:
    """Pegs above 100% of the index resolve above the index level, round-trip
    through the display function, stay capped at their ceiling when the index
    rises, and fund a hold that covers usage at the resolved price."""
    index_level = 133_000_000
    at_index = price_at(index_level, BASIS_POINTS)
    above_120 = price_at(index_level, 12_000)

    assert above_120 == 43_135_135
    assert above_120 > at_index
    assert pegged_bid_limit(index_level, 12_000, above_120) == above_120
    assert pegged_bid_limit(150_000_000, 12_000, above_120) == above_120
    assert percent_of_index_bps(above_120, index_level) == 12_000
    hold = order_hold_microdollars(above_120, [(100_000, 10_000)])
    assert hold >= usage_cost_microdollars(above_120, input_tokens=100_000, output_tokens=10_000)


def test_the_smallest_peg_still_resolves_to_a_price_the_auction_accepts() -> None:
    """A tenth of a cent per billion tokens at one basis point rounds to nothing;
    the peg resolves to the smallest price, and equal pegs still meet."""
    price = price_at(1_000, 1)

    result = clear([Bid("o1", "buyer", price, 1, 0, 0)], [Ask("a1", "seller", price, 1, 0)])

    assert price == 1
    assert (result.price, result.volume) == (1, 1)


@given(INDEX_LEVELS, PERCENTS, PRICES)
def test_a_pegged_bid_follows_its_peg_but_never_above_its_ceiling(
    index_level: int, percent: int, ceiling: int
) -> None:
    limit = pegged_bid_limit(index_level, percent, ceiling)

    assert limit == min(price_at(index_level, percent), ceiling)
    assert 1 <= limit <= ceiling


@given(
    st.lists(INDEX_LEVELS, min_size=1, max_size=6),
    PERCENTS,
    st.integers(0, 2_000_000),
    st.integers(0, 200_000),
)
def test_a_rising_index_cannot_take_a_pegged_order_past_its_hold(
    index_path: list[int], percent: int, input_tokens: int, max_output: int
) -> None:
    """Fund a request at the index it was placed at, then let the index move.
    Its limit, and so the most it can be charged, stays inside the hold."""
    ceiling = price_at(index_path[0], percent)
    hold = request_hold_microdollars(ceiling, input_tokens=input_tokens, max_output_tokens=max_output)

    for index_level in index_path:
        limit = pegged_bid_limit(index_level, percent, ceiling)
        worst = usage_cost_microdollars(limit, input_tokens=input_tokens, output_tokens=max_output)
        assert worst <= hold


@given(INDEX_LEVELS, PERCENTS, PERCENTS)
def test_a_higher_percentage_is_never_a_lower_price(index_level: int, low: int, high: int) -> None:
    low, high = sorted((low, high))

    assert price_at(index_level, low) <= price_at(index_level, high)


@given(st.integers(0, 2_000_000_000), INDEX_LEVELS)
def test_a_displayed_percentage_is_the_exact_one_to_the_nearest_basis_point(price: int, index_level: int) -> None:
    exact = Fraction(price, index_level) * WEIGHTED_PER_TOKEN * BASIS_POINTS

    assert percent_of_index_bps(price, index_level) == floor(exact + Fraction(1, 2))


@pytest.mark.parametrize(
    ("price", "index_level", "basis_points"),
    [
        (1, 100_000, 0),  # 0.37 of a point
        (5, 370_000, 1),  # exactly half a point rounds up
        (4, 370_000, 0),  # 0.4 of a point
        (35_945_945, 133_000_000, 10_000),
    ],
)
def test_a_displayed_percentage_rounds_to_the_nearest_point(price: int, index_level: int, basis_points: int) -> None:
    assert percent_of_index_bps(price, index_level) == basis_points


def test_a_percentage_can_be_displayed_for_the_smallest_price_and_index() -> None:
    assert percent_of_index_bps(0, 133_000_000) == 0
    assert percent_of_index_bps(1, 1) == 37_000


@given(st.integers(1_000_000, 5_000_000_000), st.integers(100, 20_000))
def test_a_price_reads_back_as_the_percentage_it_was_pegged_at(index_level: int, percent: int) -> None:
    """From $1 per billion tokens and 1% of index upward the display round-trips exactly."""
    assert percent_of_index_bps(price_at(index_level, percent), index_level) == percent


@given(PRICES, TOKENS, TOKENS, TOKENS)
def test_a_charge_is_the_exact_cost_to_the_nearest_microdollar(
    price: int, input_tokens: int, output_tokens: int, cached_tokens: int
) -> None:
    exact = Fraction(price * (cached_tokens + 10 * input_tokens + 40 * output_tokens), TOKENS_PER_BILLION)

    cost = usage_cost_microdollars(
        price, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens
    )

    assert abs(cost - exact) <= Fraction(1, 2)
    assert cost == floor(exact + Fraction(1, 2))


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        (49_999_999, 0),  # one input token is 10 weighted tokens: just under half a microdollar
        (50_000_000, 1),  # exactly half goes up
        (50_000_001, 1),
        (150_000_000, 2),  # 1.5
        (250_000_000, 3),  # 2.5 goes up, not to the even number
        (249_999_999, 2),
    ],
)
def test_a_charge_of_exactly_half_a_microdollar_rounds_up(price: int, expected: int) -> None:
    assert usage_cost_microdollars(price, input_tokens=1, output_tokens=0) == expected


@pytest.mark.parametrize(
    ("price", "cached_tokens", "expected"),
    [
        (499_999_999, 1, 0),  # 0.499999999 microdollars: the nearest a charge comes to half from below
        (500_000_000, 1, 1),
        (1_499_999_999, 1, 1),
        (1_000_000_001, 1_499_999_999, 1_500_000_000),  # 1,500,000,000.499999999
    ],
)
def test_a_charge_a_billionth_of_a_microdollar_under_half_rounds_down(
    price: int, cached_tokens: int, expected: int
) -> None:
    """A cached token is one weighted token, so these land on the last
    billionth before the half. No database is needed to see it."""
    exact = Fraction(price * cached_tokens, TOKENS_PER_BILLION)

    assert floor(exact + Fraction(1, 2)) == expected
    assert usage_cost_microdollars(price, input_tokens=0, output_tokens=0, cached_tokens=cached_tokens) == expected


@pytest.mark.parametrize(
    ("ceiling", "expected"),
    [
        (100_000_000, 1),  # exactly one microdollar: nothing to round
        (100_000_001, 2),  # any fraction over goes up
        (99_999_999, 1),
        (1, 1),
    ],
)
def test_a_hold_rounds_any_fraction_up(ceiling: int, expected: int) -> None:
    assert request_hold_microdollars(ceiling, input_tokens=1, max_output_tokens=0) == expected


def test_how_a_round_splits_an_order_can_change_what_it_is_charged() -> None:
    """A charge is rounded once per grant. Bob's two one-token requests cost
    exactly 3 microdollars: 2 + 2 when two providers serve them, 3 when one
    does. Bidding above Alice puts both on one provider, at the same price."""
    price = 150_000_000
    asks = [Ask("two", "p1", price, 2, sequence=1), Ask("one", "p2", price, 1, sequence=2)]
    alice = Bid("alice", "w1", 300_000_000, 1, deadline=0, sequence=1)

    def bobs_cost(limit: int) -> tuple[int, int]:
        result = clear([alice, Bid("bob", "w2", limit, 2, deadline=0, sequence=2)], asks)
        assert result.price == price
        grants = [fill.quantity for fill in result.fills if fill.order_id == "bob"]
        return len(grants), sum(usage_cost_microdollars(price, input_tokens=n, output_tokens=0) for n in grants)

    assert bobs_cost(275_000_000) == (2, 4)
    assert bobs_cost(350_000_000) == (1, 3)


def _charged(price: int, split: tuple[int, ...]) -> int:
    """What one-size requests cost when served in grants of these sizes."""
    return sum(usage_cost_microdollars(price, input_tokens=n, output_tokens=0) for n in split)


def test_two_ways_of_splitting_the_same_work_can_differ_by_more_than_a_microdollar() -> None:
    """Six one-token requests cost exactly 7.5 microdollars. Served as one and
    five they are charged 1 + 6; served two by two, 3 + 3 + 3. Each split is
    within half a microdollar per grant of 7.5, and the two differ by 2."""
    price = 125_000_000
    exact = Fraction(6 * 10 * price, TOKENS_PER_BILLION)

    assert exact == Fraction(15, 2)
    assert _charged(price, (1, 5)) == 7
    assert _charged(price, (2, 2, 2)) == 9
    assert _charged(price, (6,)) == 8
    assert _charged(price, (1, 1, 1, 1, 1, 1)) == 6


@given(PRICES, st.lists(TOKENS, min_size=1, max_size=8))
def test_work_served_in_several_grants_is_charged_within_half_a_microdollar_per_grant(
    price: int, split: list[int]
) -> None:
    exact = Fraction(sum(split) * 10 * price, TOKENS_PER_BILLION)

    assert abs(_charged(price, tuple(split)) - exact) <= Fraction(len(split), 2)


def test_the_bounds_keep_a_charge_and_a_hold_inside_sixty_four_bits() -> None:
    most = usage_cost_microdollars(MAX_PRICE, input_tokens=0, output_tokens=0, cached_tokens=MAX_WEIGHTED_TOKENS)

    assert most == MAX_CHARGE_MICRODOLLARS == 10**18 < 2**63
    assert split_fee(MAX_CHARGE_MICRODOLLARS, 0) == (MAX_CHARGE_MICRODOLLARS, 0)
    assert MAX_HOLD_MICRODOLLARS < 2**63
    assert pegged_bid_limit(MAX_INDEX_LEVEL, MAX_PERCENT_BPS, MAX_PRICE) == MAX_PRICE


def test_a_peg_can_resolve_above_the_largest_price_and_is_refused_as_a_ceiling() -> None:
    """The price bound applies where a price is held against or charged."""
    assert price_at(MAX_INDEX_LEVEL, 37_000) == MAX_PRICE
    above = price_at(MAX_INDEX_LEVEL, 37_001)

    assert above == 1_000_027_027_027
    with pytest.raises(ValueError, match="MAX_PRICE"):
        order_hold_microdollars(above, [(1, 1)])
    with pytest.raises(ValueError, match="MAX_PRICE"):
        pegged_bid_limit(MAX_INDEX_LEVEL, 37_001, above)


def test_the_index_level_and_a_peg_are_bounded() -> None:
    assert price_at(MAX_INDEX_LEVEL, MAX_PERCENT_BPS) == 27_027_027_027_027
    assert price_at(1, MAX_PERCENT_BPS) == 27
    assert price_at(1, 1) == 1
    with pytest.raises(ValueError, match="MAX_INDEX_LEVEL"):
        price_at(MAX_INDEX_LEVEL + 1, 4_000)
    with pytest.raises(ValueError, match="MAX_PERCENT_BPS"):
        price_at(133_000_000, MAX_PERCENT_BPS + 1)
    with pytest.raises(ValueError, match="MAX_INDEX_LEVEL"):
        pegged_bid_limit(MAX_INDEX_LEVEL + 1, 4_000, MAX_PRICE)
    with pytest.raises(ValueError, match="MAX_PERCENT_BPS"):
        pegged_bid_limit(133_000_000, MAX_PERCENT_BPS + 1, MAX_PRICE)


def test_an_order_has_at_most_the_largest_number_of_requests() -> None:
    """Refused by count alone: at a price of 1 these requests hold a
    microdollar each and carry ten weighted tokens."""
    assert order_hold_microdollars(1, repeat((1, 0), MAX_ORDER_REQUESTS)) == MAX_ORDER_REQUESTS
    with pytest.raises(ValueError, match="MAX_ORDER_REQUESTS"):
        order_hold_microdollars(1, repeat((1, 0), MAX_ORDER_REQUESTS + 1))


def test_an_orders_hold_is_the_sum_of_its_requests_worst_cases() -> None:
    requests = [(120_000, 4_000), (1, 0), (0, 1)]

    assert order_hold_microdollars(14_378_378, requests) == sum(
        request_hold_microdollars(14_378_378, input_tokens=i, max_output_tokens=o) for i, o in requests
    )
    assert order_hold_microdollars(14_378_378, iter(requests)) == order_hold_microdollars(14_378_378, requests)


def test_an_order_is_refused_if_its_requests_together_could_not_be_charged_as_one_grant() -> None:
    """Each of two requests fits alone, and at a price of 1 the hold is tiny;
    served together they would be one grant of twice the most a grant can
    carry."""
    half, rest = MAX_WEIGHTED_TOKENS // 20, MAX_WEIGHTED_TOKENS // 10 - MAX_WEIGHTED_TOKENS // 20

    assert order_hold_microdollars(1, [(half, 0), (rest, 0)]) == 1_000_000
    with pytest.raises(ValueError, match="one grant"):
        order_hold_microdollars(1, [(half, 0), (rest, 0), (1, 0)])
    with pytest.raises(ValueError, match="one grant"):
        order_hold_microdollars(1, [(MAX_WEIGHTED_TOKENS // 10, 0)] * 2)


def test_output_tokens_count_toward_what_one_grant_can_carry() -> None:
    """The bound is on weighted tokens, so output counts forty to one. One
    request with the most output a grant can carry fits; two do not, and
    neither does that much output with one more input token."""
    most_output = MAX_WEIGHTED_TOKENS // 40

    assert order_hold_microdollars(1, [(0, most_output)]) == 1_000_000
    with pytest.raises(ValueError, match="one grant"):
        order_hold_microdollars(1, [(0, most_output)] * 2)
    with pytest.raises(ValueError, match="one grant"):
        order_hold_microdollars(1, [(0, most_output), (1, 0)])
    with pytest.raises(ValueError, match="one grant"):
        order_hold_microdollars(1, [(1, most_output)])


def test_an_order_is_refused_if_its_hold_would_pass_the_largest_hold() -> None:
    tokens = MAX_HOLD_MICRODOLLARS // 10 // 1_000  # at MAX_PRICE one weighted token costs 1,000 microdollars

    assert order_hold_microdollars(MAX_PRICE, [(tokens, 0)]) == MAX_HOLD_MICRODOLLARS
    with pytest.raises(ValueError, match="MAX_HOLD_MICRODOLLARS"):
        order_hold_microdollars(MAX_PRICE, [(tokens, 0), (1, 0)])
    with pytest.raises(ValueError, match="at least one request"):
        order_hold_microdollars(MAX_PRICE, [])


@given(
    PRICES,
    st.lists(st.tuples(st.integers(0, 2_000_000), st.integers(0, 200_000)), min_size=1, max_size=12),
    st.data(),
)
def test_the_holds_cover_any_way_the_order_is_later_charged(
    limit_price: int, requests: list[tuple[int, int]], data: st.DataObject
) -> None:
    """Hold each request at its worst case; then charge the order in arbitrary
    grants, each at any price up to the limit, with any share of the input
    cached and any output up to the cap. The charges never pass the hold."""
    hold = order_hold_microdollars(limit_price, requests)

    charged = 0
    remaining = list(requests)
    while remaining:
        size = data.draw(st.integers(1, len(remaining)))
        grant, remaining = remaining[:size], remaining[size:]
        price = data.draw(st.integers(1, limit_price))
        cached = [data.draw(st.integers(0, i)) for i, _ in grant]
        charged += usage_cost_microdollars(
            price,
            input_tokens=sum(i - c for (i, _), c in zip(grant, cached, strict=True)),
            output_tokens=sum(data.draw(st.integers(0, o)) for _, o in grant),
            cached_tokens=sum(cached),
        )

    assert charged <= hold


@given(PRICES, st.integers(0, 2_000_000), st.integers(0, 200_000))
def test_a_hold_is_the_worst_case_rounded_up(limit_price: int, input_tokens: int, max_output: int) -> None:
    exact = Fraction(limit_price * (10 * input_tokens + 40 * max_output), TOKENS_PER_BILLION)

    assert request_hold_microdollars(limit_price, input_tokens=input_tokens, max_output_tokens=max_output) == ceil(exact)


# Past 2**53 a float no longer holds every integer, so amounts this large are
# where arithmetic that left the integers would show. Each case below was
# picked because the same division done in floating point gives another answer.


@pytest.mark.parametrize(
    ("ceiling", "input_tokens"),
    [
        (999_999_999_999, 99_999_999_999),
        (894_631_060_835, 87_723_573_803_224),
        (117_277_357_122, 62_331_665_244_955),
        (726_705_182_963, 14_927_213_486_566),
        (MAX_PRICE, MAX_WEIGHTED_TOKENS // 10),
    ],
)
def test_a_hold_is_exact_at_the_largest_amounts(ceiling: int, input_tokens: int) -> None:
    exact = Fraction(ceiling * 10 * input_tokens, TOKENS_PER_BILLION)

    assert request_hold_microdollars(ceiling, input_tokens=input_tokens, max_output_tokens=0) == ceil(exact)


def test_a_hold_a_hundred_millionth_over_a_whole_microdollar_still_rounds_up() -> None:
    """The exact cost here is 999,999,999,989,000.00000001 microdollars."""
    exact = Fraction(999_999_999_999 * 10 * 99_999_999_999, TOKENS_PER_BILLION)
    assert exact == 999_999_999_989_000 + Fraction(1, 100_000_000)

    hold = request_hold_microdollars(999_999_999_999, input_tokens=99_999_999_999, max_output_tokens=0)

    assert hold == 999_999_999_989_001
    assert order_hold_microdollars(999_999_999_999, [(99_999_999_999, 0)]) == hold


@pytest.mark.parametrize(
    ("price", "output_tokens"),
    [
        (386_420_279_320, 19_462_513_615_650),
        (538_198_211_840, 13_768_655_919_531),
        (559_136_332_663, 11_998_236_208_015),
        (MAX_PRICE, MAX_WEIGHTED_TOKENS // 40),
    ],
)
def test_a_charge_is_exact_at_the_largest_amounts(price: int, output_tokens: int) -> None:
    exact = Fraction(price * 40 * output_tokens, TOKENS_PER_BILLION)

    charge = usage_cost_microdollars(price, input_tokens=0, output_tokens=output_tokens)

    assert charge == floor(exact + Fraction(1, 2))


@pytest.mark.parametrize(
    ("index_level", "percent"),
    [
        (945_566_028_254, 727_803),
        (757_462_954_812, 895_011),
        (570_349_160_470, 898_551),
        (MAX_INDEX_LEVEL, MAX_PERCENT_BPS),
    ],
)
def test_a_pegged_price_is_exact_at_the_largest_index_and_peg(index_level: int, percent: int) -> None:
    exact = Fraction(index_level * percent, BASIS_POINTS) / WEIGHTED_PER_TOKEN

    assert price_at(index_level, percent) == floor(exact)


@pytest.mark.parametrize(
    ("price", "index_level"),
    [(4_823_998_959_965, 28), (8_660_035_058_396, 122), (2_953_785_568_161, 29)],
)
def test_a_displayed_percentage_is_exact_however_large(price: int, index_level: int) -> None:
    exact = Fraction(price, index_level) * WEIGHTED_PER_TOKEN * BASIS_POINTS

    assert percent_of_index_bps(price, index_level) == floor(exact + Fraction(1, 2))


def test_a_percentage_is_displayed_for_a_price_or_an_index_above_its_bound() -> None:
    """It is for display and has no upper bound: a peg can resolve above the
    largest price, and the tape has to be able to show it."""
    assert percent_of_index_bps(MAX_PRICE + 1, 1) == 37_000_000_000_037_000
    assert percent_of_index_bps(1, MAX_INDEX_LEVEL + 1) == 0
    assert percent_of_index_bps(37 * (MAX_PRICE + 1), 10 * (MAX_INDEX_LEVEL + 1)) == 136_900


@pytest.mark.parametrize(
    ("cost", "fee_bps"),
    [
        (916_873_537_591_391_504, 9_434),
        (222_601_199_217_527_036, 5_108),
        (480_932_774_746_432_573, 4_030),
        (MAX_CHARGE_MICRODOLLARS, BASIS_POINTS - 1),
    ],
)
def test_a_fee_split_is_exact_at_the_largest_charges(cost: int, fee_bps: int) -> None:
    provider, fee = split_fee(cost, fee_bps)

    assert fee == floor(Fraction(cost * fee_bps, BASIS_POINTS))
    assert provider + fee == cost


@given(st.integers(0, 10**13), st.integers(0, BASIS_POINTS))
def test_a_fee_split_loses_nothing_and_rounds_toward_the_provider(cost: int, fee_bps: int) -> None:
    provider, fee = split_fee(cost, fee_bps)

    assert provider + fee == cost
    assert fee == floor(Fraction(cost * fee_bps, BASIS_POINTS))
    assert provider >= 0 and fee >= 0


@pytest.mark.parametrize(
    "attempt",
    [
        lambda: price_at(0, 4_000),
        lambda: price_at(-1, 4_000),
        lambda: price_at(133_000_000, 0),
        lambda: price_at(133_000_000, -1),
        lambda: price_at(MAX_INDEX_LEVEL + 1, 4_000),
        lambda: price_at(133_000_000, MAX_PERCENT_BPS + 1),
        lambda: pegged_bid_limit(133_000_000, 4_000, 0),
        lambda: pegged_bid_limit(133_000_000, 4_000, MAX_PRICE + 1),
        lambda: percent_of_index_bps(1, 0),
        lambda: percent_of_index_bps(1, -1),
        lambda: percent_of_index_bps(-1, 1),
        lambda: weighted_tokens(input_tokens=-1, output_tokens=0),
        lambda: weighted_tokens(input_tokens=0, output_tokens=-1),
        lambda: weighted_tokens(input_tokens=0, output_tokens=0, cached_tokens=-1),
        lambda: usage_cost_microdollars(-1, input_tokens=1, output_tokens=1),
        lambda: usage_cost_microdollars(0, input_tokens=1, output_tokens=1),
        lambda: usage_cost_microdollars(MAX_PRICE + 1, input_tokens=1, output_tokens=1),
        lambda: usage_cost_microdollars(1, input_tokens=1, output_tokens=-1),
        lambda: usage_cost_microdollars(1, input_tokens=0, output_tokens=0, cached_tokens=MAX_WEIGHTED_TOKENS + 1),
        lambda: request_hold_microdollars(-1, input_tokens=1, max_output_tokens=1),
        lambda: request_hold_microdollars(0, input_tokens=1, max_output_tokens=1),
        lambda: request_hold_microdollars(MAX_PRICE + 1, input_tokens=1, max_output_tokens=1),
        lambda: request_hold_microdollars(1, input_tokens=1, max_output_tokens=-1),
        lambda: request_hold_microdollars(1, input_tokens=MAX_WEIGHTED_TOKENS // 10 + 1, max_output_tokens=0),
        lambda: split_fee(-1, 100),
        lambda: split_fee(MAX_CHARGE_MICRODOLLARS + 1, 100),
        lambda: split_fee(1, -1),
        lambda: split_fee(1, BASIS_POINTS + 1),
    ],
)
def test_nonsense_inputs_are_refused(attempt: object) -> None:
    with pytest.raises(ValueError):
        attempt()  # type: ignore[operator]


@pytest.mark.parametrize(
    "attempt",
    [
        lambda: weighted_tokens(input_tokens=1.0, output_tokens=0),  # type: ignore[arg-type]
        lambda: weighted_tokens(input_tokens=0, output_tokens=1.0),  # type: ignore[arg-type]
        lambda: weighted_tokens(input_tokens=0, output_tokens=0, cached_tokens=1.0),  # type: ignore[arg-type]
        lambda: weighted_tokens(input_tokens=True, output_tokens=0),
        lambda: price_at(133_000_000.0, 4_000),  # type: ignore[arg-type]
        lambda: price_at(133_000_000, 4_000.0),  # type: ignore[arg-type]
        lambda: pegged_bid_limit(133_000_000, 4_000, 50_000_000.0),  # type: ignore[arg-type]
        lambda: percent_of_index_bps(1.0, 1),  # type: ignore[arg-type]
        lambda: percent_of_index_bps(1, 1.0),  # type: ignore[arg-type]
        lambda: usage_cost_microdollars(1.0, input_tokens=1, output_tokens=1),  # type: ignore[arg-type]
        lambda: usage_cost_microdollars(1, input_tokens=1.0, output_tokens=1),  # type: ignore[arg-type]
        lambda: request_hold_microdollars(1.0, input_tokens=1, max_output_tokens=1),  # type: ignore[arg-type]
        lambda: request_hold_microdollars(1, input_tokens=1, max_output_tokens=1.0),  # type: ignore[arg-type]
        lambda: order_hold_microdollars(1.0, [(1, 1)]),  # type: ignore[arg-type]
        lambda: order_hold_microdollars(1, [(1.0, 1)]),  # type: ignore[list-item]
        lambda: split_fee(1.0, 100),  # type: ignore[arg-type]
        lambda: split_fee(1, 100.0),  # type: ignore[arg-type]
        lambda: split_fee(True, 100),
    ],
)
def test_a_number_that_is_not_a_whole_number_is_refused(attempt: object) -> None:
    """Every one of these would otherwise compute: 1.0 passes any range check
    an int passes. A float in, a float out, and an amount nobody rounded."""
    with pytest.raises(ValueError, match="whole number"):
        attempt()  # type: ignore[operator]


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize(
    "call",
    [
        lambda f: weighted_tokens(input_tokens=f, output_tokens=0),
        lambda f: weighted_tokens(input_tokens=0, output_tokens=f),
        lambda f: weighted_tokens(input_tokens=0, output_tokens=0, cached_tokens=f),
        lambda f: price_at(f, 4_000),
        lambda f: price_at(133_000_000, f),
        lambda f: pegged_bid_limit(f, 4_000, 50_000_000),
        lambda f: pegged_bid_limit(133_000_000, f, 50_000_000),
        lambda f: pegged_bid_limit(133_000_000, 4_000, f),
        lambda f: percent_of_index_bps(f, 1),
        lambda f: percent_of_index_bps(1, f),
        lambda f: usage_cost_microdollars(f, input_tokens=1, output_tokens=1),
        lambda f: usage_cost_microdollars(1, input_tokens=f, output_tokens=1),
        lambda f: usage_cost_microdollars(1, input_tokens=1, output_tokens=f),
        lambda f: usage_cost_microdollars(1, input_tokens=1, output_tokens=1, cached_tokens=f),
        lambda f: request_hold_microdollars(f, input_tokens=1, max_output_tokens=1),
        lambda f: request_hold_microdollars(1, input_tokens=f, max_output_tokens=1),
        lambda f: request_hold_microdollars(1, input_tokens=1, max_output_tokens=f),
        lambda f: order_hold_microdollars(f, [(1, 1)]),
        lambda f: order_hold_microdollars(f, []),
        lambda f: order_hold_microdollars(1, [(f, 1)]),
        lambda f: order_hold_microdollars(1, [(1, f)]),
        lambda f: split_fee(f, 100),
        lambda f: split_fee(1, f),
    ],
    ids=[
        "weighted_tokens.input_tokens",
        "weighted_tokens.output_tokens",
        "weighted_tokens.cached_tokens",
        "price_at.index_level",
        "price_at.percent_bps",
        "pegged_bid_limit.index_level",
        "pegged_bid_limit.percent_bps",
        "pegged_bid_limit.ceiling",
        "percent_of_index_bps.price",
        "percent_of_index_bps.index_level",
        "usage_cost_microdollars.price",
        "usage_cost_microdollars.input_tokens",
        "usage_cost_microdollars.output_tokens",
        "usage_cost_microdollars.cached_tokens",
        "request_hold_microdollars.ceiling",
        "request_hold_microdollars.input_tokens",
        "request_hold_microdollars.max_output_tokens",
        "order_hold_microdollars.ceiling",
        "order_hold_microdollars.ceiling_empty",
        "order_hold_microdollars.request_input",
        "order_hold_microdollars.request_max_output",
        "split_fee.cost_microdollars",
        "split_fee.fee_bps",
    ],
)
def test_booleans_are_refused_for_every_numeric_argument(call: object, flag: bool) -> None:
    with pytest.raises(ValueError, match="whole number"):
        call(flag)  # type: ignore[operator]
