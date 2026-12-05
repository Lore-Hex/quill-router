"""Prices and charges for the token auction. Integers only.

The unit of work is the weighted token: a cached input token counts 1, an
uncached input token 10 and an output token 40. A price is microdollars per
billion weighted tokens, so one number fixes a whole rate card with no
rounding: the input rate is 10 times the price, the output rate 40 times.

The grade index quotes a blended token under its published mix of 80 cached,
17 uncached input and 3 output tokens per hundred, which is 3.7 weighted
tokens per token. "40% of index" is resolved against the index level at the
moment of each round. Bids and offers resolve through the same function, so
equal percentages meet. It rounds down, by less than a millionth of a dollar
per billion weighted tokens; a result below 1 becomes 1, the smallest price.

A pegged bid also has a ceiling, the absolute price its hold was sized for.
The index can rise while an order waits; the order's limit never rises past
the ceiling, so no charge can exceed the hold.

A charge is rounded to the microdollar once per grant, so work served in k
grants is charged within k/2 microdollars of its exact cost. Two ways of
splitting the same work can therefore differ by up to half a microdollar for
every grant in either, and nothing else about a charge depends on how a round
split it.

This module and lifecycle.py check the bounds below, and the schema repeats
each on the column that stores it. A price that is charged, held against or
used as a ceiling is at most MAX_PRICE. An order has at most
MAX_ORDER_REQUESTS requests, which together carry at most
MAX_WEIGHTED_TOKENS in the worst case, so any grant, which is some of one
order's requests, can be charged. An order's hold is at most
MAX_HOLD_MICRODOLLARS. The index level is at most MAX_INDEX_LEVEL and a peg
at most MAX_PERCENT_BPS. A peg can still resolve above MAX_PRICE: it is
refused where it would become a ceiling, and an offer priced above MAX_PRICE
can meet no bid. ``percent_of_index_bps`` is for display and has no upper
bound. Every function here also refuses a number that is not an int (a
float, even 2.0, or a bool), so no amount is computed outside the integers.

clearing.py checks none of this: it takes any integers. A round fits the
tables because of what its book is built from. A bid's limit is at most its
ceiling and the round's price is never above a bid it fills; a bid's
quantity is an order's open work and an offer's is its free capacity
(lifecycle.free_capacity), so no fill passes either bound. The round's
totals are sums over the book, at most a million for each order or offer,
so they fit a 64-bit column while a side of the book has fewer than about
nine trillion entries. Nothing checks that today: the transaction that
builds the book is to refuse a larger one.
"""

from __future__ import annotations

from collections.abc import Iterable

from trusted_router.token_auction.lifecycle import MAX_ORDER_REQUESTS, is_whole

CACHED_WEIGHT = 1
INPUT_WEIGHT = 10
OUTPUT_WEIGHT = 40

# The index's reference mix, per hundred tokens (nytokenexchange methodology).
MIX_CACHED = 80
MIX_INPUT = 17
MIX_OUTPUT = 3
_MIX_TOKENS = MIX_CACHED + MIX_INPUT + MIX_OUTPUT
_MIX_WEIGHTED = MIX_CACHED * CACHED_WEIGHT + MIX_INPUT * INPUT_WEIGHT + MIX_OUTPUT * OUTPUT_WEIGHT

BASIS_POINTS = 10_000
TOKENS_PER_BILLION = 1_000_000_000

# A price is at most a million dollars per billion weighted tokens, far above
# any model's. An order's requests together, and so any grant, carry at most
# 10**15 weighted tokens, so a charge is at most 10**18 microdollars and fits
# 64 bits. An order's whole hold is at most a billion dollars.
MAX_PRICE = 10**12
MAX_WEIGHTED_TOKENS = 10**15
MAX_HOLD_MICRODOLLARS = 10**15
MAX_CHARGE_MICRODOLLARS = MAX_WEIGHTED_TOKENS * MAX_PRICE // TOKENS_PER_BILLION

# The index is at most a million dollars per billion tokens and a peg at most
# a hundred times the index, both far above any real value.
MAX_INDEX_LEVEL = 10**12
MAX_PERCENT_BPS = 1_000_000


def weighted_tokens(*, input_tokens: int, output_tokens: int, cached_tokens: int = 0) -> int:
    """Usage in weighted tokens. ``input_tokens`` excludes cached input."""
    if not is_whole(input_tokens, output_tokens, cached_tokens):
        raise ValueError("token counts are whole numbers")
    if min(input_tokens, output_tokens, cached_tokens) < 0:
        raise ValueError("token counts cannot be negative")
    return cached_tokens * CACHED_WEIGHT + input_tokens * INPUT_WEIGHT + output_tokens * OUTPUT_WEIGHT


def price_at(index_level: int, percent_bps: int) -> int:
    """The price of a limit pegged at ``percent_bps`` of the grade index.

    ``index_level`` is the index in microdollars per billion tokens, the
    index's own unit: $133 per billion tokens is 133_000_000. The result is
    never below 1, the smallest price, so every peg resolves to a price the
    auction accepts. It can be above MAX_PRICE: see the module docstring.
    """
    if not is_whole(index_level, percent_bps):
        raise ValueError("the index level and percent_bps are whole numbers")
    if not 0 < index_level <= MAX_INDEX_LEVEL:
        raise ValueError("the index level must be positive and at most MAX_INDEX_LEVEL")
    if not 0 < percent_bps <= MAX_PERCENT_BPS:
        raise ValueError("percent_bps must be positive and at most MAX_PERCENT_BPS")
    return max(1, index_level * percent_bps * _MIX_TOKENS // (_MIX_WEIGHTED * BASIS_POINTS))


def pegged_bid_limit(index_level: int, percent_bps: int, ceiling: int) -> int:
    """A pegged bid's limit for one round: its peg, but never above ``ceiling``.

    ``ceiling`` is the price the order's hold was sized for, so the limit, and
    with it any price the order can trade at, stays inside what was held.
    """
    _check_price(ceiling)
    return min(price_at(index_level, percent_bps), ceiling)


def percent_of_index_bps(price: int, index_level: int) -> int:
    """A price as basis points of the index, to the nearest point, for display."""
    if not is_whole(price, index_level):
        raise ValueError("a price and the index level are whole numbers")
    if price < 0 or index_level <= 0:
        raise ValueError("price cannot be negative and the index level must be positive")
    numerator = price * _MIX_WEIGHTED * BASIS_POINTS
    denominator = index_level * _MIX_TOKENS
    return (2 * numerator + denominator) // (2 * denominator)


def usage_cost_microdollars(
    price: int, *, input_tokens: int, output_tokens: int, cached_tokens: int = 0
) -> int:
    """What a grant's usage costs at the round's price, to the nearest microdollar."""
    _check_price(price)
    units = weighted_tokens(
        input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens
    )
    _check_units(units)
    return (units * price + TOKENS_PER_BILLION // 2) // TOKENS_PER_BILLION


def request_hold_microdollars(ceiling: int, *, input_tokens: int, max_output_tokens: int) -> int:
    """The most one request can cost at the order's ceiling, rounded up.

    Every input token is counted as uncached and the output at its cap, so the
    sum of these over an order's requests covers any way the order is later
    split into grants, at any price up to ``ceiling``.
    """
    _check_price(ceiling)
    units = weighted_tokens(input_tokens=input_tokens, output_tokens=max_output_tokens)
    _check_units(units)
    return -(-units * ceiling // TOKENS_PER_BILLION)


def order_hold_microdollars(ceiling: int, requests: Iterable[tuple[int, int]]) -> int:
    """The hold for a whole order: its requests' worst cases at the ceiling, summed.

    ``requests`` gives (input_tokens, max_output_tokens) for each request. An
    order is refused if it has no requests or more than MAX_ORDER_REQUESTS, if
    its requests together could exceed MAX_WEIGHTED_TOKENS, so that any grant
    can be charged, or if its hold would exceed MAX_HOLD_MICRODOLLARS.
    """
    _check_price(ceiling)
    hold = units = count = 0
    for input_tokens, max_output_tokens in requests:
        count += 1
        if count > MAX_ORDER_REQUESTS:
            raise ValueError("an order has at most MAX_ORDER_REQUESTS requests")
        hold += request_hold_microdollars(
            ceiling, input_tokens=input_tokens, max_output_tokens=max_output_tokens
        )
        units += weighted_tokens(input_tokens=input_tokens, output_tokens=max_output_tokens)
    if count == 0:
        raise ValueError("an order needs at least one request")
    if units > MAX_WEIGHTED_TOKENS:
        raise ValueError("the order's requests could exceed what one grant can carry")
    if hold > MAX_HOLD_MICRODOLLARS:
        raise ValueError("the order's hold would exceed MAX_HOLD_MICRODOLLARS")
    return hold


def split_fee(cost_microdollars: int, fee_bps: int) -> tuple[int, int]:
    """Split a charge into (provider earnings, exchange fee). Nothing is lost.

    The fee rounds down, so a remainder smaller than a microdollar stays with
    the provider.
    """
    if not is_whole(cost_microdollars, fee_bps):
        raise ValueError("a charge and fee_bps are whole numbers")
    if not 0 <= cost_microdollars <= MAX_CHARGE_MICRODOLLARS:
        raise ValueError("a charge cannot be negative or above MAX_CHARGE_MICRODOLLARS")
    if not 0 <= fee_bps <= BASIS_POINTS:
        raise ValueError("fee_bps must be between 0 and 10000")
    fee = cost_microdollars * fee_bps // BASIS_POINTS
    return cost_microdollars - fee, fee


def _check_price(price: int) -> None:
    if not is_whole(price):
        raise ValueError("a price is a whole number")
    if not 0 < price <= MAX_PRICE:
        raise ValueError("a price must be positive and at most MAX_PRICE")


def _check_units(units: int) -> None:
    if units > MAX_WEIGHTED_TOKENS:
        raise ValueError("more weighted tokens than one grant can carry")
