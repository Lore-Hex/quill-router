"""The token auction's call auction: worked rounds, then properties.

The properties are checked against definitions written independently of the
engine's walk (a demand and supply count at every price, an order statistic
over every request and slot), so a wrong walk cannot agree with itself.
"""

from __future__ import annotations

import dataclasses
from collections import Counter

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trusted_router.token_auction.clearing import (
    INSTANT_PREMIUM_BPS,
    Ask,
    Bid,
    Clearing,
    Fill,
    clear,
    clear_solo,
    instant_floor,
    solo_clearing_price,
)
from trusted_router.token_auction.lifecycle import MAX_OFFER_CONCURRENCY, MAX_ORDER_REQUESTS
from trusted_router.token_auction.pricing import (
    BASIS_POINTS,
    MAX_PRICE,
    percent_of_index_bps,
    price_at,
    usage_cost_microdollars,
)

BUYERS = ("w1", "w2", "w3", "w4")
SELLERS = ("p1", "p2")


def bid(order_id: str, owner: str, limit: int, quantity: int = 1, *, deadline: int = 100, sequence: int = 0) -> Bid:
    return Bid(order_id, owner, limit, quantity, deadline, sequence)


def ask(offer_id: str, owner: str, limit: int, quantity: int = 1, *, sequence: int = 0) -> Ask:
    return Ask(offer_id, owner, limit, quantity, sequence)


# --- Worked rounds -----------------------------------------------------------


def test_nothing_trades_when_the_best_bid_is_below_the_cheapest_offer() -> None:
    result = clear([bid("o1", "w1", 29)], [ask("a1", "p1", 30, 64)])

    assert result == Clearing(
        price=None, volume=0, fills=(), demand_at_price=0, supply_at_price=0, self_match_blocked=()
    )


def test_an_empty_book_clears_to_nothing() -> None:
    assert clear([], []).volume == 0
    assert clear([bid("o1", "w1", 50)], []).price is None
    assert clear([], [ask("a1", "p1", 30)]).price is None


def test_a_book_read_once_from_an_iterator_clears_like_a_list() -> None:
    """A round reads its book from a cursor. Every use the auction makes of
    the book shows here: the blocked order, the offers out of price order,
    the totals at the price."""
    bids = [bid("o1", "w1", 50, 3), bid("own", "p1", 90), bid("o2", "w2", 45, 2)]
    asks = [ask("a2", "p2", 40, 2), ask("a1", "p1", 30, 2)]

    result = clear(iter(bids), iter(asks))

    assert result == clear(bids, asks)
    assert result == Clearing(
        price=45,
        volume=4,
        fills=(Fill("o1", "a1", 2), Fill("o1", "a2", 1), Fill("o2", "a2", 1)),
        demand_at_price=5,
        supply_at_price=4,
        self_match_blocked=("own",),
    )


def test_an_empty_iterator_on_either_side_clears_to_nothing() -> None:
    assert clear(iter([]), iter([])).volume == 0
    assert clear(iter([bid("o1", "w1", 50)]), iter([])).price is None
    assert clear(iter([]), iter([ask("a1", "p1", 30)])).price is None


def test_a_buyer_alone_in_the_book_pays_the_offer_price_not_its_limit() -> None:
    """A batch far larger than one round's capacity still pays the provider's price."""
    result = clear([bid("o1", "w1", 50, 10_000)], [ask("a1", "p1", 30, 64)])

    assert result.price == 30
    assert result.volume == 64
    assert result.fills == (Fill("o1", "a1", 64),)


def test_outranking_another_buyer_costs_that_buyers_bid() -> None:
    result = clear(
        [bid("o1", "w1", 50, 10_000, sequence=1), bid("o2", "w2", 45, 500, sequence=2), bid("o3", "w3", 35, 9, sequence=3)],
        [ask("a1", "p1", 30, 64)],
    )

    assert result.price == 45
    assert result.fills == (Fill("o1", "a1", 64),)


def test_the_only_buyer_served_is_not_bidding_against_its_own_waiting_work() -> None:
    result = clear(
        [bid("o1", "w1", 50, 100, sequence=1), bid("o2", "w1", 45, 100, sequence=2), bid("o3", "w3", 35, 9, sequence=3)],
        [ask("a1", "p1", 30, 64)],
    )

    assert result.price == 35


def test_a_buyer_left_wanting_behind_another_pays_its_own_limit() -> None:
    """Two buyers are served and the second still has work waiting: the textbook price."""
    result = clear(
        [bid("small", "w1", 70, 4, sequence=1), bid("large", "w2", 50, 10_000, sequence=2)],
        [ask("a1", "p1", 30, 64)],
    )

    assert result.fills == (Fill("small", "a1", 4), Fill("large", "a1", 60))
    assert result.price == 50


def test_leaving_one_slot_for_the_buyer_behind_does_not_make_priority_free() -> None:
    result = clear(
        [bid("ahead", "w1", 70, 63, sequence=1), bid("behind", "w2", 50, 10_000, sequence=2)],
        [ask("a1", "p1", 30, 64)],
    )

    assert result.fills == (Fill("ahead", "a1", 63), Fill("behind", "a1", 1))
    assert result.price == 50


def test_orders_pooled_in_one_account_are_one_buyer() -> None:
    """The same two orders as above, placed by one account: the exception
    follows the account, so its own waiting work no longer sets the price."""
    result = clear(
        [bid("small", "w1", 70, 4, sequence=1), bid("large", "w1", 50, 10_000, sequence=2)],
        [ask("a1", "p1", 30, 64)],
    )

    assert result.fills == (Fill("small", "a1", 4), Fill("large", "a1", 60))
    assert result.price == 30


def test_a_buyer_can_put_its_own_larger_request_first_by_bidding_more_for_it() -> None:
    """A round counts requests and a charge counts tokens. A buyer alone, with
    a 100-token request worth 50 a token to it and a 10,000-token request
    worth 40, gains more from the large one, and gets it into the one free
    slot by bidding 60 for it. Nobody else is outranked and the price is the same."""
    offers = [ask("a1", "p1", 30_000_000)]
    truthful = [bid("small", "w1", 50_000_000, sequence=1), bid("large", "w1", 40_000_000, sequence=2)]
    reordered = [truthful[0], bid("large", "w1", 60_000_000, sequence=2)]

    honest, jumped = clear(truthful, offers), clear(reordered, offers)

    assert (honest.fills, honest.price) == ((Fill("small", "a1", 1),), 30_000_000)
    assert (jumped.fills, jumped.price) == ((Fill("large", "a1", 1),), 30_000_000)

    def gain(worth: int, tokens: int) -> int:
        return usage_cost_microdollars(worth, input_tokens=tokens, output_tokens=0) - usage_cost_microdollars(
            30_000_000, input_tokens=tokens, output_tokens=0
        )

    assert (gain(50_000_000, 100), gain(40_000_000, 10_000)) == (20, 1_000)


def test_asking_for_less_can_still_pay_as_in_any_uniform_price_auction() -> None:
    """The rule does not remove demand reduction; this pins what it looks like."""
    offers = [ask("a1", "p1", 30, 100)]
    other = bid("other", "w2", 45, 1, sequence=2)

    assert clear([bid("big", "w1", 50, 100, sequence=1), other], offers).price == 45
    assert clear([bid("big", "w1", 44, 100, sequence=1), other], offers).price == 44
    assert clear([bid("big", "w1", 50, 99, sequence=1), other], offers).price == 30


def test_a_providers_dearest_offer_sets_the_price_a_lone_buyer_pays() -> None:
    """A provider can offer most of its capacity low and a little of it high.
    A lone buyer who can pay the high price pays it for every request; one
    who cannot pays the low one. That is a supply curve, and the rule keeps it."""
    offers = [ask("most", "p1", 30, 64, sequence=1), ask("a-little", "p1", 49, 1, sequence=2)]

    cannot_reach = clear([bid("o1", "w1", 48, 100)], offers)
    can_reach = clear([bid("o1", "w1", 60, 100)], offers)

    assert (cannot_reach.price, cannot_reach.volume) == (30, 64)
    assert (can_reach.price, can_reach.volume) == (49, 65)


def test_against_a_lone_buyer_offering_below_cost_can_pay() -> None:
    """The exception takes a lone buyer's waiting work out of the price, so an
    offer placed at that buyer's limit sets the price in its place. Three
    slots cost this provider 6 each. Offered at 6 they do not trade and five
    slots clear at 2, its cost. Offered at 3, one trades at a loss of 3 and
    lifts the other five by 1 each. Under the textbook rule the buyer's own
    bid of 3 would already be the price, and the cheaper offer could only lose."""
    bids = [bid("o0", "w1", 5, 2, sequence=1), bid("o1", "w1", 3, 4, sequence=2)]
    cost = {"a0": 2, "a1": 6, "a2": 2}

    def outcome(dear_slots_offered_at: int) -> tuple[int | None, int, int]:
        result = clear(
            bids,
            [
                ask("a0", "p1", 2, 1, sequence=1),
                ask("a1", "p1", dear_slots_offered_at, 3, sequence=2),
                ask("a2", "p1", 2, 4, sequence=3),
            ],
        )
        assert result.price is not None
        gain = sum(fill.quantity * (result.price - cost[fill.offer_id]) for fill in result.fills)
        return result.price, result.volume, gain

    assert outcome(6) == (2, 5, 0)
    assert outcome(3) == (3, 6, 2)


def test_an_offer_that_is_never_delivered_still_moves_the_price() -> None:
    """A fill counts in its round whether or not the work is later done. Five
    slots offered by an account that will not serve them take the second
    buyer out of the price the first one pays."""
    bids = [bid("big", "w1", 60, 10, sequence=1), bid("small", "w2", 40, 5, sequence=2)]
    real = ask("real", "p1", 10, 10, sequence=1)

    without = clear(bids, [real])
    with_it = clear(bids, [real, ask("unserved", "p2", 10, 5, sequence=2)])

    assert (without.price, without.fills) == (40, (Fill("big", "real", 10),))
    assert (with_it.price, with_it.fills) == (10, (Fill("big", "real", 10), Fill("small", "unserved", 5)))


def test_splitting_work_into_tiny_orders_shaves_only_the_rounding() -> None:
    """Each grant's charge rounds on its own, so a hundred orders of one
    request can be charged less than one order of the hundred: at most half
    a microdollar a grant. Each request here costs 0.4 microdollars."""
    price = 4_000_000
    offers = [ask("a1", "p1", price, 100)]

    def grants_and_charge(bids: list[Bid]) -> tuple[int, int]:
        result = clear(bids, offers)
        assert (result.price, result.volume) == (price, 100)
        charges = [
            usage_cost_microdollars(price, input_tokens=10 * fill.quantity, output_tokens=0) for fill in result.fills
        ]
        return len(charges), sum(charges)

    assert grants_and_charge([bid("whole", "w1", price, 100)]) == (1, 40)
    assert grants_and_charge([bid(f"piece-{i:03d}", "w1", price, 1, sequence=i) for i in range(100)]) == (100, 0)


def test_overbidding_can_change_how_an_order_is_split_and_so_its_rounding() -> None:
    """Bidding above its value moves the second buyer ahead in the queue, onto
    two providers where it would have had three. The price is the same and
    the rounding is not: six requests that cost 1.25 microdollars each are
    charged 9 in grants of two, two and two, and 7 in grants of one and five.
    The difference, 2, is more than half a microdollar for each grant of
    either outcome alone and within half for each grant of both."""
    price = 125_000_000
    offers = [
        ask("a1", "p1", price, 1, sequence=1),
        ask("a2", "p2", price, 5, sequence=2),
        ask("a3", "p3", price, 2, sequence=3),
        ask("a4", "p4", price, 2, sequence=4),
        ask("a5", "p5", price, 2, sequence=5),
    ]
    first = bid("first", "w1", 200_000_000, 6, sequence=1)

    def second_buyer(limit: int) -> tuple[list[int], int]:
        result = clear([first, bid("second", "w2", limit, 6, sequence=2)], offers)
        assert result.price == price
        grants = [fill.quantity for fill in result.fills if fill.order_id == "second"]
        return grants, sum(usage_cost_microdollars(price, input_tokens=quantity, output_tokens=0) for quantity in grants)

    assert second_buyer(150_000_000) == ([2, 2, 2], 9)
    assert second_buyer(250_000_000) == ([1, 5], 7)


def test_every_fill_trades_at_the_dearest_offer_that_was_needed() -> None:
    result = clear([bid("o1", "w1", 50, 5)], [ask("a1", "p1", 30, 3, sequence=1), ask("a2", "p2", 40, 10, sequence=2)])

    assert result.price == 40
    assert result.fills == (Fill("o1", "a1", 3), Fill("o1", "a2", 2))
    assert (result.demand_at_price, result.supply_at_price) == (5, 13)


def test_a_limit_keeps_a_buyer_out_of_dearer_capacity() -> None:
    result = clear([bid("o1", "w1", 39, 5)], [ask("a1", "p1", 30, 3, sequence=1), ask("a2", "p2", 40, 10, sequence=2)])

    assert result.price == 30
    assert result.volume == 3


def test_the_earlier_deadline_goes_first_at_the_same_price() -> None:
    result = clear(
        [bid("late", "w1", 40, 5, deadline=900, sequence=1), bid("soon", "w2", 40, 5, deadline=200, sequence=2)],
        [ask("a1", "p1", 30, 5)],
    )

    assert result.fills == (Fill("soon", "a1", 5),)
    assert result.price == 40


def test_claiming_an_earlier_deadline_is_free_priority_at_a_price() -> None:
    """The deadline is whatever the buyer says, and an order that expires
    costs nothing. So a buyer who could wait two days gains by asking for two
    hours: at the same price it is served first."""
    offers = [ask("a1", "p1", 30, 10)]
    other = bid("other", "w2", 50, 10, deadline=24 * 3600, sequence=1)

    honest = clear([other, bid("mine", "w1", 50, 10, deadline=48 * 3600, sequence=2)], offers)
    claimed = clear([other, bid("mine", "w1", 50, 10, deadline=2 * 3600, sequence=2)], offers)

    assert honest.fills == (Fill("other", "a1", 10),)
    assert claimed.fills == (Fill("mine", "a1", 10),)
    assert honest.price == claimed.price == 50


def test_the_earlier_arrival_goes_first_at_the_same_price_and_deadline() -> None:
    """The ids sort the other way, so it is the arrival that decides."""
    result = clear(
        [bid("a-came-second", "w1", 40, 5, sequence=2), bid("b-came-first", "w2", 40, 5, sequence=1)],
        [ask("a1", "p1", 30, 5)],
    )

    assert result.fills == (Fill("b-came-first", "a1", 5),)


def test_the_earlier_offer_is_used_first_at_the_same_price() -> None:
    """The ids sort the other way, so it is the arrival that decides."""
    result = clear(
        [bid("o1", "w1", 40, 5)],
        [ask("a-came-second", "p2", 30, 5, sequence=2), ask("b-came-first", "p1", 30, 5, sequence=1)],
    )

    assert result.fills == (Fill("o1", "b-came-first", 5),)


def test_a_complete_tie_goes_by_id_whichever_way_the_book_is_read() -> None:
    """Same price, deadline and arrival on the bids; same price and arrival on
    the offers. One slot is wanted and two are offered. The ids and the
    owners sort in opposite orders, so it is the id that decides."""
    bids = [bid("a", "w2", 50, sequence=7), bid("z", "w1", 50, sequence=7)]
    asks = [ask("m", "p2", 30, sequence=3), ask("n", "p1", 30, sequence=3)]

    one_slot = [clear(book, asks[:1]) for book in (bids, bids[::-1])]
    one_bid = [clear(bids[:1], book) for book in (asks, asks[::-1])]

    assert [result.fills for result in one_slot] == [(Fill("a", "m", 1),)] * 2
    assert [result.fills for result in one_bid] == [(Fill("a", "m", 1),)] * 2


def test_the_records_of_a_round_are_never_changed_in_place() -> None:
    """A book is read and a result returned; neither is edited afterwards.
    The records have no per-instance dictionary, so a book of a hundred
    thousand bids stays small."""
    result = clear([bid("o1", "w1", 30)], [ask("a1", "p1", 20)])

    for record in (bid("o1", "w1", 30), ask("a1", "p1", 20), result.fills[0], result):
        field = dataclasses.fields(record)[0].name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(record, field, getattr(record, field))
        assert not hasattr(record, "__dict__")


def test_a_bid_above_the_index_outranks_a_lower_one_and_can_clear_above_the_index() -> None:
    """Nothing caps a bid at 100% of the index. With less capacity than demand,
    the bid pegged above 100% is served first, and the round clears above the
    index level when another above-index bid is left wanting or an above-index
    offer is needed."""
    index_level = 133_000_000
    at_index = price_at(index_level, BASIS_POINTS)
    bid_120 = price_at(index_level, 12_000)
    bid_110 = price_at(index_level, 11_000)
    bid_90 = price_at(index_level, 9_000)
    offer_80 = price_at(index_level, 8_000)
    offer_105 = price_at(index_level, 10_500)

    demand_driven = clear(
        [
            bid("above-120", "w1", bid_120, 5, sequence=1),
            bid("above-110", "w2", bid_110, 5, sequence=2),
            bid("below-90", "w3", bid_90, 5, sequence=3),
        ],
        [ask("a1", "p1", offer_80, 5)],
    )
    assert demand_driven.fills == (Fill("above-120", "a1", 5),)
    assert demand_driven.price == bid_110
    assert demand_driven.price > at_index
    assert percent_of_index_bps(demand_driven.price, index_level) == 11_000

    supply_driven = clear(
        [bid("above-120", "w1", bid_120, 5, sequence=1), bid("below-90", "w2", bid_90, 5, sequence=2)],
        [ask("a1", "p1", offer_105, 5)],
    )
    assert supply_driven.fills == (Fill("above-120", "a1", 5),)
    assert supply_driven.price == offer_105
    assert supply_driven.price > at_index
    assert percent_of_index_bps(supply_driven.price, index_level) == 10_500


def test_a_provider_cannot_buy_its_own_capacity() -> None:
    result = clear(
        [bid("own", "p1", 90, 5, sequence=1), bid("o2", "w2", 40, 2, sequence=2)],
        [ask("a1", "p1", 30, 5)],
    )

    assert result.self_match_blocked == ("own",)
    assert result.fills == (Fill("o2", "a1", 2),)
    assert result.price == 30


def test_blocked_orders_are_reported_in_id_order_whichever_way_the_book_is_read() -> None:
    bids = [bid("z", "p1", 90), bid("a", "p1", 80)]

    assert [clear(book, [ask("a1", "p1", 30)]).self_match_blocked for book in (bids, bids[::-1])] == [("a", "z")] * 2


def test_a_blocked_order_is_reported_even_when_nothing_trades() -> None:
    result = clear([bid("own", "p1", 90)], [ask("a1", "p1", 30)])

    assert result.self_match_blocked == ("own",)
    assert result.volume == 0


@pytest.mark.parametrize(
    ("bids", "asks", "message"),
    [
        ([bid("o1", "w1", 5), bid("o1", "w2", 6)], [], "duplicate order_id"),
        ([], [ask("a1", "p1", 5), ask("a1", "p2", 6)], "duplicate offer_id"),
        ([bid("o1", "w1", 5, 0)], [], "order o1"),
        ([bid("o1", "w1", 5, -1)], [], "order o1"),
        ([bid("o1", "w1", 0, 1)], [], "order o1"),
        ([bid("o1", "w1", -1, 1)], [], "order o1"),
        ([], [ask("a1", "p1", 5, 0)], "offer a1"),
        ([], [ask("a1", "p1", 5, -1)], "offer a1"),
        ([], [ask("a1", "p1", 0, 1)], "offer a1"),
        ([], [ask("a1", "p1", -1, 1)], "offer a1"),
        # A bid that will sit the round out, its owner having an offer, is checked all the same.
        ([bid("o1", "p1", 5, 0)], [ask("a1", "p1", 5)], "order o1"),
        ([bid("o1", "p1", -1, 1)], [ask("a1", "p1", 5)], "order o1"),
    ],
)
def test_a_malformed_book_is_refused(bids: list[Bid], asks: list[Ask], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        clear(bids, asks)
    with pytest.raises(ValueError, match=message):
        clear(iter(bids), iter(asks))


@pytest.mark.parametrize(
    ("bids", "asks", "message"),
    [
        ([Bid("o1", "w1", 5.0, 1, 0, 0)], [], "order o1"),  # type: ignore[arg-type]
        ([Bid("o1", "w1", 5, 1.0, 0, 0)], [], "order o1"),  # type: ignore[arg-type]
        ([Bid("o1", "w1", 5, 1, 0.0, 0)], [], "order o1"),  # type: ignore[arg-type]
        ([Bid("o1", "w1", 5, 1, 0, 0.0)], [], "order o1"),  # type: ignore[arg-type]
        ([Bid("o1", "w1", 5, True, 0, 0)], [], "order o1"),
        ([], [Ask("a1", "p1", 5.0, 1, 0)], "offer a1"),  # type: ignore[arg-type]
        ([], [Ask("a1", "p1", 5, 1.0, 0)], "offer a1"),  # type: ignore[arg-type]
        ([], [Ask("a1", "p1", 5, 1, 0.0)], "offer a1"),  # type: ignore[arg-type]
        ([], [Ask("a1", "p1", 5, True, 0)], "offer a1"),
        ([Bid("o1", "p1", 5, 1.0, 0, 0)], [Ask("a1", "p1", 5, 1, 0)], "order o1"),  # type: ignore[arg-type]
    ],
)
def test_a_book_with_a_number_that_is_not_whole_is_refused(
    bids: list[Bid], asks: list[Ask], message: str
) -> None:
    """A float that equals a whole number, or True, in any one field. Each
    would otherwise clear, and put a float into a fill or a total."""
    with pytest.raises(ValueError, match=f"{message} has a number that is not a whole number"):
        clear(bids, asks)


@pytest.mark.parametrize("bad", [1j, "1", None])
@pytest.mark.parametrize("field", ["limit_price", "quantity", "sequence"])
def test_a_mixed_type_offer_book_raises_value_error_not_type_error(bad: object, field: str) -> None:
    """Validation runs before sorting: a malformed offer alongside a good one
    with the same priority prefix still raises ValueError, never TypeError."""
    good = ask("good", "p2", 1, 1, sequence=0)
    malformed = dataclasses.replace(ask("bad", "p1", 1, 1, sequence=0), **{field: bad})  # type: ignore[arg-type]

    for offers in ([malformed, good], [good, malformed]):
        with pytest.raises(ValueError, match="offer bad has a number that is not a whole number"):
            clear([], offers)
        with pytest.raises(ValueError, match="offer bad has a number that is not a whole number"):
            clear([], iter(offers))


@pytest.mark.parametrize("bad", [1j, "1", None])
@pytest.mark.parametrize("field", ["limit_price", "quantity", "deadline", "sequence"])
def test_a_mixed_type_bid_book_raises_value_error_not_type_error(bad: object, field: str) -> None:
    good = bid("good", "w2", 1, 1, deadline=100, sequence=0)
    malformed = dataclasses.replace(bid("bad", "w1", 1, 1, deadline=100, sequence=0), **{field: bad})  # type: ignore[arg-type]

    for orders in ([malformed, good], [good, malformed]):
        with pytest.raises(ValueError, match="order bad has a number that is not a whole number"):
            clear(orders, [])
        with pytest.raises(ValueError, match="order bad has a number that is not a whole number"):
            clear(iter(orders), [])


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("field", ["limit_price", "quantity", "deadline", "sequence"])
def test_booleans_are_refused_for_every_numeric_bid_field(field: str, flag: bool) -> None:
    malformed = dataclasses.replace(bid("o1", "w1", 5, 1, deadline=100, sequence=0), **{field: flag})

    with pytest.raises(ValueError, match="order o1 has a number that is not a whole number"):
        clear([malformed], [ask("a1", "p1", 1, 1)])


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("field", ["limit_price", "quantity", "sequence"])
def test_booleans_are_refused_for_every_numeric_ask_field(field: str, flag: bool) -> None:
    malformed = dataclasses.replace(ask("a1", "p1", 1, 1, sequence=0), **{field: flag})

    with pytest.raises(ValueError, match="offer a1 has a number that is not a whole number"):
        clear([bid("o1", "w1", 5, 1)], [malformed])


def test_a_book_built_inside_the_bounds_clears_to_a_round_the_tables_can_store() -> None:
    """clear() bounds nothing itself. A bid's limit is at most MAX_PRICE and
    the price is never above a bid it fills; quantities are an order's open
    work and an offer's free capacity, so no fill passes either bound. An
    offer whose peg resolved above MAX_PRICE meets no bid."""
    result = clear(
        [
            bid("o1", "w1", MAX_PRICE, MAX_ORDER_REQUESTS),
            bid("o2", "w2", MAX_PRICE - 1, MAX_ORDER_REQUESTS),
        ],
        [
            ask("a1", "p1", MAX_PRICE, MAX_OFFER_CONCURRENCY),
            ask("a2", "p2", MAX_PRICE + 1, MAX_OFFER_CONCURRENCY),
        ],
    )

    assert result.price == MAX_PRICE
    assert result.fills == (Fill("o1", "a1", min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY)),)
    assert (result.demand_at_price, result.supply_at_price) == (MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY)


def test_a_rounds_totals_fit_their_columns_until_a_side_has_nine_trillion_entries() -> None:
    """A total is a sum over the book, at most a million for each order or
    offer, and its column is 64-bit. So the first book too large for the
    tables has more than nine trillion entries on one side. Nothing refuses
    such a book today: the transaction that builds the book is to."""
    largest_entry = max(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY)

    assert (2**63 - 1) // largest_entry == 9_223_372_036_854


# --- Properties --------------------------------------------------------------


@st.composite
def books(
    draw: st.DrawFn, sellers: tuple[str, ...] = SELLERS, *, tied_arrivals: bool = False
) -> tuple[list[Bid], list[Ask]]:
    """Small books with few prices, owners and deadlines, so ties are common.

    Arrivals are distinct, as the exchange's sequence makes them, and in no
    relation to the ids, so a property that holds by arrival cannot hold by
    id instead. ``tied_arrivals`` asks for books where only the id is left
    to tell two orders apart."""
    arrival = st.integers(0, 1) if tied_arrivals else None
    bid_arrivals = draw(st.permutations(range(draw(st.integers(0, 8)))))
    ask_arrivals = draw(st.permutations(range(draw(st.integers(0, 6)))))
    bids = [
        Bid(
            order_id=f"o{i}",
            owner=draw(st.sampled_from(BUYERS)),
            limit_price=draw(st.integers(1, 12)),
            quantity=draw(st.integers(1, 6)),
            deadline=draw(st.integers(0, 2)),
            sequence=arrived if arrival is None else draw(arrival),
        )
        for i, arrived in enumerate(bid_arrivals)
    ]
    asks = [
        Ask(
            offer_id=f"a{i}",
            owner=draw(st.sampled_from(sellers)),
            limit_price=draw(st.integers(1, 12)),
            quantity=draw(st.integers(1, 6)),
            sequence=arrived if arrival is None else draw(arrival),
        )
        for i, arrived in enumerate(ask_arrivals)
    ]
    return bids, asks


def _filled(result: Clearing) -> tuple[Counter[str], Counter[str]]:
    by_order: Counter[str] = Counter()
    by_offer: Counter[str] = Counter()
    for fill in result.fills:
        by_order[fill.order_id] += fill.quantity
        by_offer[fill.offer_id] += fill.quantity
    return by_order, by_offer


def _most_that_can_trade(bids: list[Bid], asks: list[Ask]) -> int:
    """The textbook definition: the best, over every price, of min(demand, supply)."""
    prices = {b.limit_price for b in bids} | {a.limit_price for a in asks}
    return max(
        (
            min(
                sum(b.quantity for b in bids if b.limit_price >= price),
                sum(a.quantity for a in asks if a.limit_price <= price),
            )
            for price in prices
        ),
        default=0,
    )


@given(books())
def test_volume_is_the_most_that_can_trade(book: tuple[list[Bid], list[Ask]]) -> None:
    bids, asks = book

    assert clear(bids, asks).volume == _most_that_can_trade(bids, asks)


@given(books())
def test_fills_account_for_exactly_the_volume_and_never_exceed_an_order(
    book: tuple[list[Bid], list[Ask]],
) -> None:
    bids, asks = book
    result = clear(bids, asks)
    by_order, by_offer = _filled(result)

    assert all(fill.quantity > 0 for fill in result.fills)
    assert sum(by_order.values()) == sum(by_offer.values()) == result.volume
    assert all(by_order[b.order_id] <= b.quantity for b in bids)
    assert all(by_offer[a.offer_id] <= a.quantity for a in asks)
    assert set(by_order) <= {b.order_id for b in bids}
    assert set(by_offer) <= {a.offer_id for a in asks}
    assert (result.price is None) == (result.volume == 0) == (not result.fills)


@given(books())
def test_the_one_price_is_inside_every_filled_limit(book: tuple[list[Bid], list[Ask]]) -> None:
    bids, asks = book
    result = clear(bids, asks)
    by_order, by_offer = _filled(result)

    for b in bids:
        if by_order[b.order_id]:
            assert result.price is not None and result.price <= b.limit_price
    for a in asks:
        if by_offer[a.offer_id]:
            assert result.price is not None and result.price >= a.limit_price


def _textbook_price(bids: list[Bid], asks: list[Ask]) -> int:
    """The lowest price that clears a book, defined without the engine: write
    every request and every slot as a unit of its own; with N requests it is
    the N-th smallest of all their limits."""
    units = sorted(
        [b.limit_price for b in bids for _ in range(b.quantity)]
        + [a.limit_price for a in asks for _ in range(a.quantity)]
    )
    return units[sum(b.quantity for b in bids) - 1]


@given(books())
def test_the_price_is_the_textbook_one_once_a_lone_buyers_waiting_work_is_set_aside(
    book: tuple[list[Bid], list[Ask]],
) -> None:
    """With two or more buyers served the price is the textbook's lowest
    clearing price. With one, it is the textbook price of the same book in
    which that buyer asked only for what it received."""
    bids, asks = book
    result = clear(bids, asks)
    if result.price is None:
        return
    by_order, _ = _filled(result)
    served = {b.owner for b in bids if by_order[b.order_id]}
    if len(served) == 1:
        bids = [
            dataclasses.replace(b, quantity=by_order[b.order_id]) if b.owner in served else b
            for b in bids
            if b.owner not in served or by_order[b.order_id]
        ]

    assert result.price == _textbook_price(bids, asks)


@given(books())
def test_the_price_is_the_dearest_offer_used_or_the_best_bid_left_wanting(
    book: tuple[list[Bid], list[Ask]],
) -> None:
    bids, asks = book
    result = clear(bids, asks)
    if result.price is None:
        return
    by_order, by_offer = _filled(result)
    served = {b.owner for b in bids if by_order[b.order_id]}
    dearest_used = max(a.limit_price for a in asks if by_offer[a.offer_id])
    left_wanting = [
        b.limit_price for b in bids if by_order[b.order_id] < b.quantity and served != {b.owner}
    ]

    assert result.price == max([dearest_used, *left_wanting])


@given(books())
def test_no_cheaper_capacity_is_left_idle_and_priority_is_never_free(
    book: tuple[list[Bid], list[Ask]],
) -> None:
    """Every offer below the price is used up, and a bid left wanting above the
    price can only belong to the round's one buyer: nobody is served ahead of
    a better bid without paying at least that bid."""
    bids, asks = book
    result = clear(bids, asks)
    if result.price is None:
        return
    by_order, by_offer = _filled(result)
    served = {b.owner for b in bids if by_order[b.order_id]}

    assert all(by_offer[a.offer_id] == a.quantity for a in asks if a.limit_price < result.price)
    for b in bids:
        if by_order[b.order_id] < b.quantity and b.limit_price > result.price:
            assert served == {b.owner}


@given(books())
def test_the_volume_is_all_the_demand_or_all_the_supply_at_the_price(
    book: tuple[list[Bid], list[Ask]],
) -> None:
    """Whichever side is shorter at the price trades in full: if willing
    demand and willing supply were both left over, they would have traded."""
    bids, asks = book
    result = clear(bids, asks)
    if result.price is None:
        assert (result.demand_at_price, result.supply_at_price) == (0, 0)
        return

    assert result.demand_at_price == sum(b.quantity for b in bids if b.limit_price >= result.price)
    assert result.supply_at_price == sum(a.quantity for a in asks if a.limit_price <= result.price)
    assert result.volume == min(result.demand_at_price, result.supply_at_price)


@given(books())
def test_priority_is_never_jumped(book: tuple[list[Bid], list[Ask]]) -> None:
    """Once an order goes short, nothing behind it in the queue is filled."""
    bids, asks = book
    result = clear(bids, asks)
    by_order, by_offer = _filled(result)

    short = False
    for b in sorted(bids, key=lambda b: (-b.limit_price, b.deadline, b.sequence)):
        assert not (short and by_order[b.order_id])
        short = short or by_order[b.order_id] < b.quantity
    short = False
    for a in sorted(asks, key=lambda a: (a.limit_price, a.sequence)):
        assert not (short and by_offer[a.offer_id])
        short = short or by_offer[a.offer_id] < a.quantity


def _surplus(owner: str, truthful: list[Bid], result: Clearing) -> int:
    """What a round is worth to a buyer whose true values are its limits in
    ``truthful``, when its requests are all one size: the requests it got,
    valued best first (the most they could be worth), less what it paid."""
    if result.price is None:
        return 0
    owner_of = {b.order_id: b.owner for b in truthful}
    received = sum(f.quantity for f in result.fills if owner_of[f.order_id] == owner)
    worth, left = 0, received
    for b in sorted((b for b in truthful if b.owner == owner), key=lambda b: -b.limit_price):
        take = min(left, b.quantity)
        worth += take * b.limit_price
        left -= take
    return worth - received * result.price


def test_jumping_the_queue_with_a_low_value_order_does_not_pay() -> None:
    """w2 values its second order at 3. Bidding 9 for it wins three slots ahead
    of w1, but w1 is left wanting, so they cost 8 each: more than they are worth."""
    offers = [ask("a1", "p1", 1, 5)]
    truthful = [bid("o1", "w1", 8, 4, sequence=1), bid("o2", "w2", 6, 6, sequence=2), bid("o3", "w2", 3, 3, sequence=3)]
    inflated = [*truthful[:2], bid("o3", "w2", 9, 3, sequence=3)]

    honest, jumped = clear(truthful, offers), clear(inflated, offers)

    assert (honest.price, _surplus("w2", truthful, honest)) == (6, 0)
    assert (jumped.price, _surplus("w2", truthful, jumped)) == (8, -6)


@given(books())
def test_bidding_above_your_value_never_pays(book: tuple[list[Bid], list[Ask]]) -> None:
    """With requests of one size, priority is not worth buying: whatever a
    higher bid wins from another buyer, it wins at a price of at least the bid
    it displaced. Every order is tried at every higher limit."""
    bids, asks = book
    honest = clear(bids, asks)

    for chosen in bids:
        for limit in range(chosen.limit_price + 1, 14):
            inflated = [
                dataclasses.replace(b, limit_price=limit) if b.order_id == chosen.order_id else b for b in bids
            ]
            assert _surplus(chosen.owner, bids, clear(inflated, asks)) <= _surplus(chosen.owner, bids, honest)


@given(books(sellers=(*SELLERS, "w1"), tied_arrivals=True), st.randoms(use_true_random=False))
def test_the_order_of_the_inputs_does_not_matter(
    book: tuple[list[Bid], list[Ask]], rng: object
) -> None:
    """Over books with complete ties and with buyers who also sell, so the
    tie-break and the list of blocked orders are both exercised."""
    bids, asks = book
    shuffled_bids, shuffled_asks = list(bids), list(asks)
    rng.shuffle(shuffled_bids)  # type: ignore[attr-defined]
    rng.shuffle(shuffled_asks)  # type: ignore[attr-defined]

    assert clear(shuffled_bids, shuffled_asks) == clear(bids, asks)


@given(books(sellers=(*SELLERS, "w1")))
def test_a_book_can_be_handed_over_as_it_is_read(book: tuple[list[Bid], list[Ask]]) -> None:
    """Iterators that can be read once give the round a list gives."""
    bids, asks = book

    assert clear(iter(bids), iter(asks)) == clear(bids, asks)


@given(books(sellers=(*SELLERS, "w1")))
def test_an_account_never_trades_with_itself(book: tuple[list[Bid], list[Ask]]) -> None:
    bids, asks = book
    sellers = {a.owner for a in asks}
    result = clear(bids, asks)
    owner_of_order = {b.order_id: b.owner for b in bids}
    owner_of_offer = {a.offer_id: a.owner for a in asks}

    assert all(owner_of_order[f.order_id] != owner_of_offer[f.offer_id] for f in result.fills)
    assert result.self_match_blocked == tuple(sorted(b.order_id for b in bids if b.owner in sellers))
    # Blocked orders are simply absent: the rest of the round is unchanged.
    without = clear([b for b in bids if b.owner not in sellers], asks)
    assert dataclasses.replace(result, self_match_blocked=()) == without


@given(books(), st.data())
def test_splitting_an_order_changes_nothing(book: tuple[list[Bid], list[Ask]], data: st.DataObject) -> None:
    """Two pieces of one order that keep its place in the queue get the price
    and total fill of the whole. Arrival sequences are distinct, as the
    exchange's sequence makes them."""
    bids, asks = book
    splittable = [b for b in bids if b.quantity > 1]
    if not splittable:
        return
    whole = data.draw(st.sampled_from(splittable))
    first = data.draw(st.integers(1, whole.quantity - 1))
    # Doubling every sequence leaves room for the second piece right behind the first.
    spaced = [dataclasses.replace(b, sequence=2 * b.sequence) for b in bids]
    pieces = [
        dataclasses.replace(b, quantity=first) if b.order_id == whole.order_id else b for b in spaced
    ] + [
        dataclasses.replace(
            whole, order_id="piece", quantity=whole.quantity - first, sequence=2 * whole.sequence + 1
        )
    ]

    before, after = clear(bids, asks), clear(pieces, asks)

    assert (after.price, after.volume) == (before.price, before.volume)
    before_fill, _ = _filled(before)
    after_fill, _ = _filled(after)
    assert after_fill[whole.order_id] + after_fill["piece"] == before_fill[whole.order_id]


def test_raising_a_filled_orders_limit_can_change_which_provider_serves_it() -> None:
    asks = [ask("cheap", "p1", 20), ask("dear", "p2", 30)]

    before = clear([bid("o1", "w1", 50, sequence=1), bid("o2", "w2", 40, sequence=2)], asks)
    after = clear([bid("o1", "w1", 50, sequence=1), bid("o2", "w2", 60, sequence=2)], asks)

    assert before.fills == (Fill("o1", "cheap", 1), Fill("o2", "dear", 1))
    assert after.fills == (Fill("o2", "cheap", 1), Fill("o1", "dear", 1))
    assert (before.price, after.price) == (30, 30)


@given(books(), st.data())
def test_raising_the_limit_of_a_filled_order_moves_neither_the_price_nor_any_quantity(
    book: tuple[list[Bid], list[Ask]], data: st.DataObject
) -> None:
    """The price, the volume, and how much every order and every offer trades
    stay as they were. Which offer serves which order can change."""
    bids, asks = book
    before = clear(bids, asks)
    before_fill, _ = _filled(before)
    full = [b for b in bids if before_fill[b.order_id] == b.quantity]
    if not full:
        return
    winner = data.draw(st.sampled_from(full))
    raised = [
        dataclasses.replace(b, limit_price=b.limit_price + data.draw(st.integers(1, 20)))
        if b.order_id == winner.order_id
        else b
        for b in bids
    ]

    after = clear(raised, asks)

    assert (after.price, after.volume) == (before.price, before.volume)
    assert _filled(after) == _filled(before)


# --- Solo rounds (Pool Instant) ----------------------------------------------


def test_solo_clearing_price_is_buyers_limit_not_marginal_ask() -> None:
    assert solo_clearing_price(50, 30) == 50
    assert solo_clearing_price(50, 50) == 50


def test_clear_solo_fills_cheapest_first_at_buyers_limit_when_filled_whole() -> None:
    asks = [
        ask("dear", "p2", 40, 10, sequence=2),
        ask("cheap", "p1", 30, 3, sequence=1),
        ask("within-limit-unused", "p3", 45, 7, sequence=3),
        ask("above-limit", "p4", 51, 9, sequence=4),
    ]
    result = clear_solo(bid("o1", "w1", 50, 5), asks)

    assert result == Clearing(
        price=50,
        volume=5,
        fills=(Fill("o1", "cheap", 3), Fill("o1", "dear", 2)),
        demand_at_price=5,
        supply_at_price=20,
        self_match_blocked=(),
    )


def test_clear_solo_fills_in_part_at_buyers_limit_and_never_uses_ask_above_bid() -> None:
    asks = [
        ask("a1", "p1", 25, 3, sequence=1),
        ask("a2", "p2", 35, 4, sequence=2),
        ask("too-dear", "p3", 51, 10, sequence=3),
    ]
    result = clear_solo(bid("o1", "w1", 50, 10), asks)

    assert result == Clearing(
        price=50,
        volume=7,
        fills=(Fill("o1", "a1", 3), Fill("o1", "a2", 4)),
        demand_at_price=10,
        supply_at_price=7,
        self_match_blocked=(),
    )
    assert result.volume == min(result.demand_at_price, result.supply_at_price)


def test_clear_solo_uses_an_offer_priced_exactly_at_the_buyers_limit() -> None:
    """Once the limit clears the floor (set here by the cheapest offer), an
    offer is used when its limit is at or below the buyer's limit: equal counts."""
    asks = [
        ask("cheap", "p3", 40, 1, sequence=0),
        ask("at-limit", "p1", 50, 4, sequence=1),
        ask("one-above", "p2", 51, 4, sequence=2),
    ]
    result = clear_solo(bid("o1", "w1", 50, 6), asks)

    assert result == Clearing(
        price=50,
        volume=5,
        fills=(Fill("o1", "cheap", 1), Fill("o1", "at-limit", 4)),
        demand_at_price=6,
        supply_at_price=5,
        self_match_blocked=(),
    )


def test_instant_floor_is_the_premium_over_the_higher_of_cheapest_offer_and_waiting_bid() -> None:
    assert INSTANT_PREMIUM_BPS == 1_000
    assert instant_floor(40, None) == 44
    assert instant_floor(40, 30) == 44  # a waiting bid below the cheapest offer does not lower it
    assert instant_floor(40, 50) == 55
    assert instant_floor(41, None) == 46  # 45.1, rounded up to a whole price
    assert instant_floor(1, None) == 2
    assert instant_floor(10, None) == 11
    for bad in (0, -1, True, 1.5, "40"):
        with pytest.raises(ValueError, match="cheapest_ask_price"):
            instant_floor(bad, None)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="waiting_bid"):
            instant_floor(40, bad)  # type: ignore[arg-type]


def test_clear_solo_trades_only_at_or_above_the_floor() -> None:
    """The cheapest offer sets the floor alone, and the best waiting bid
    raises it but never lowers it. A limit exactly at the floor trades; one
    below trades nothing, with no other effect."""
    asks = [ask("cheap", "p1", 40, 3, sequence=1), ask("dear", "p2", 45, 3, sequence=2)]
    no_trade = Clearing(
        price=None, volume=0, fills=(), demand_at_price=0, supply_at_price=0, self_match_blocked=()
    )

    assert clear_solo(bid("o1", "w1", 43, 2), asks) == no_trade
    assert clear_solo(bid("o1", "w1", 44, 2), asks) == Clearing(
        price=44,
        volume=2,
        fills=(Fill("o1", "cheap", 2),),
        demand_at_price=2,
        supply_at_price=3,
        self_match_blocked=(),
    )

    assert clear_solo(bid("o1", "w1", 44, 2), asks, waiting_bid=30).volume == 2
    assert instant_floor(40, 49) == 54
    assert clear_solo(bid("o1", "w1", 53, 5), asks, waiting_bid=49) == no_trade
    assert clear_solo(bid("o1", "w1", 54, 5), asks, waiting_bid=49) == Clearing(
        price=54,
        volume=5,
        fills=(Fill("o1", "cheap", 3), Fill("o1", "dear", 2)),
        demand_at_price=5,
        supply_at_price=6,
        self_match_blocked=(),
    )
    with pytest.raises(ValueError, match="waiting_bid"):
        clear_solo(bid("o1", "w1", 54, 5), asks, waiting_bid=0)


def test_clear_solo_floor_does_not_hide_a_self_match() -> None:
    """The buyer's own offer is reported as before, even when the limit is
    below the floor."""
    blocked = clear_solo(bid("own", "p1", 31, 5), [ask("a1", "p1", 30, 5)], waiting_bid=90)
    assert blocked.self_match_blocked == ("own",)
    assert blocked.volume == 0


def test_clear_solo_ranks_equal_price_offers_by_earlier_arrival_then_id() -> None:
    asks = [
        ask("a-second", "p2", 30, 5, sequence=2),
        ask("b-first", "p1", 30, 5, sequence=1),
    ]
    assert clear_solo(bid("o1", "w1", 40, 5), asks).fills == (Fill("o1", "b-first", 5),)

    tied = [ask("z-id", "p1", 30, 5, sequence=7), ask("a-id", "p2", 30, 5, sequence=7)]
    assert [clear_solo(bid("o1", "w1", 40, 5), order).fills for order in (tied, tied[::-1])] == [
        (Fill("o1", "a-id", 5),)
    ] * 2


def test_clear_solo_trades_nothing_when_no_ask_is_at_or_below_bid_or_book_empty() -> None:
    empty = Clearing(
        price=None,
        volume=0,
        fills=(),
        demand_at_price=0,
        supply_at_price=0,
        self_match_blocked=(),
    )
    assert clear_solo(bid("o1", "w1", 29, 5), [ask("a1", "p1", 30, 10)]) == empty
    assert clear_solo(bid("o1", "w1", 50, 5), []) == empty
    assert clear_solo(bid("o1", "w1", 50, 5), iter([])) == empty


def test_clear_solo_blocks_and_reports_buyers_own_offer_same_as_clear() -> None:
    only_own = clear_solo(bid("own", "p1", 90, 5), [ask("a1", "p1", 30, 5)])
    assert only_own == Clearing(
        price=None,
        volume=0,
        fills=(),
        demand_at_price=0,
        supply_at_price=0,
        self_match_blocked=("own",),
    )

    with_other = clear_solo(
        bid("own", "p1", 90, 5),
        [ask("a1", "p1", 30, 5), ask("a2", "p2", 40, 5)],
    )
    assert with_other == Clearing(
        price=None,
        volume=0,
        fills=(),
        demand_at_price=0,
        supply_at_price=0,
        self_match_blocked=("own",),
    )


def test_clear_solo_validates_inputs_and_reads_iterator_once() -> None:
    asks = [ask("a2", "p2", 40, 2, sequence=2), ask("a1", "p1", 30, 2, sequence=1)]
    b = bid("o1", "w1", 50, 3)
    assert clear_solo(b, iter(asks)) == clear_solo(b, asks)

    with pytest.raises(ValueError, match="duplicate offer_id"):
        clear_solo(b, [ask("a1", "p1", 30), ask("a1", "p2", 40)])
    with pytest.raises(ValueError, match="order o1"):
        clear_solo(bid("o1", "w1", 0, 1), asks)
    with pytest.raises(ValueError, match="order o1"):
        clear_solo(Bid("o1", "p1", 50, True, 0, 0), [ask("a1", "p1", 30)])
    with pytest.raises(ValueError, match="offer a1"):
        clear_solo(b, [ask("a1", "p1", -1, 1)])


@given(books(sellers=(*SELLERS, "w1"), tied_arrivals=True), st.randoms(use_true_random=False))
def test_clear_solo_properties_and_permutation_invariance(
    book: tuple[list[Bid], list[Ask]], rng: object
) -> None:
    bids, asks = book
    if not bids:
        return
    solo_bid = bids[0]
    shuffled_asks = list(asks)
    rng.shuffle(shuffled_asks)  # type: ignore[attr-defined]

    result = clear_solo(solo_bid, asks)
    assert clear_solo(solo_bid, shuffled_asks) == result
    assert clear_solo(solo_bid, iter(asks)) == result

    sellers = {a.owner for a in asks}
    if solo_bid.owner in sellers:
        assert result.self_match_blocked == (solo_bid.order_id,)
        assert result.volume == 0
        assert result.price is None
        assert result.fills == ()
        return

    assert result.self_match_blocked == ()
    eligible_supply = sum(a.quantity for a in asks if a.limit_price <= solo_bid.limit_price)
    clears_floor = bool(asks) and solo_bid.limit_price >= instant_floor(
        min(a.limit_price for a in asks), None
    )
    expected_volume = min(solo_bid.quantity, eligible_supply) if clears_floor else 0
    assert result.volume == expected_volume
    assert sum(f.quantity for f in result.fills) == result.volume
    ask_by_id = {a.offer_id: a for a in asks}
    for fill in result.fills:
        assert fill.order_id == solo_bid.order_id
        assert fill.quantity <= ask_by_id[fill.offer_id].quantity
        assert ask_by_id[fill.offer_id].limit_price <= solo_bid.limit_price
        assert ask_by_id[fill.offer_id].owner != solo_bid.owner

    if expected_volume == 0:
        assert result.price is None
        assert result.demand_at_price == 0
        assert result.supply_at_price == 0
    else:
        assert result.price == solo_bid.limit_price
        assert result.demand_at_price == solo_bid.quantity
        assert result.supply_at_price == eligible_supply
        assert result.volume == min(result.demand_at_price, result.supply_at_price)
