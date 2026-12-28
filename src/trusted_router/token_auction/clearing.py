"""One round of the call auction for one grade.

Capacity goes to the highest bids first, cheapest offers first, and every fill
in the round trades at one price, the lowest that clears the round: the
dearest offer that had to be used, or the best bid left wanting, whichever is
higher.

One exception to that textbook rule. Capacity is a flow (a provider frees a
few slots a round) and an order is a stock (a batch can hold thousands of
requests), so a large order is filled a little each round and always has work
left over. Counted as a bid left wanting, that remainder would make a buyer
pay its full limit every round for capacity nobody else asked for. So when
one buyer took everything that traded, its own unfilled work does not count.
The consequences:

* a buyer alone in a round pays the provider's price, not its own limit;
* a buyer served while another is left wanting pays at least that buyer's
  bid, so priority over another buyer is never free;
* when several buyers are served and the last of them is left wanting, the
  price is that buyer's own limit, as in any uniform-price auction;
* splitting an order into pieces that keep its place in the queue changes
  neither the price nor the fill (each piece's charge still rounds on its
  own: pricing.py).

The exception is narrow on purpose. If no served buyer's remainder counted, a
buyer could bid high, take most of a round, leave one slot to the buyer behind
it, and pay only the provider's price.

What the rule leaves, as any uniform-price auction does: bidding below your
value, or for less work, can pay. More follows from how a round counts. The
exception follows the account, so orders pooled in one account are one buyer.
A round counts requests while a charge counts tokens, so a buyer can put its
own larger requests first by bidding more for them. A lone buyer pays the
dearest offer used, so a provider's own offers set that price: a little
capacity offered high, or even below cost at that buyer's limit, can pay. At
a price the earlier deadline goes first, and the deadline is the buyer's
word. And a fill moves the price whether or not its work is later delivered.
The design document gives a worked round for each, and a test pins each.

Priority decides who is served when capacity is short:

* bids: higher limit price, then earlier deadline, then earlier arrival;
* offers: lower limit price, then earlier arrival.

Whatever is still tied goes by id, so the result is the same for any ordering
of the inputs. Prices and quantities are integers in whatever unit the caller
uses, and a number that is not an int is refused; nothing here rounds, and
nothing here bounds them. A round fits the exchange's tables when its book is
built from bounded orders and offers and is not too large (pricing.py says
how). The book may be any iterable: it is read once.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Bid:
    """A buyer's open order: the most it will pay, for work it still wants done."""

    order_id: str
    owner: str
    limit_price: int
    quantity: int
    deadline: int
    sequence: int


@dataclass(frozen=True, slots=True)
class Ask:
    """A provider's offer: the least it will accept, for capacity free this round."""

    offer_id: str
    owner: str
    limit_price: int
    quantity: int
    sequence: int


@dataclass(frozen=True, slots=True)
class Fill:
    """Work from one order assigned to one offer, at the round's price."""

    order_id: str
    offer_id: str
    quantity: int


@dataclass(frozen=True, slots=True)
class Clearing:
    """The outcome of a round.

    ``price`` is None when nothing traded. ``demand_at_price`` and
    ``supply_at_price`` are the quantities willing to trade at the price; their
    difference is the imbalance a published tape reports. ``self_match_blocked``
    lists the orders kept out of the round because their owner also had an
    offer in it.
    """

    price: int | None
    volume: int
    fills: tuple[Fill, ...]
    demand_at_price: int
    supply_at_price: int
    self_match_blocked: tuple[str, ...]


def clear(bids: Iterable[Bid], asks: Iterable[Ask]) -> Clearing:
    """Clear one round. Raises ValueError for a book no round should see."""
    all_bids = list(bids)
    all_asks = list(asks)
    _check_book(all_bids, all_asks)
    book_asks = sorted(all_asks, key=_ask_priority)

    # An account never trades with itself: a provider buying its own capacity
    # would print volume and a price with no economic transfer behind them.
    # Its bids sit the round out; its offers stay.
    sellers = {ask.owner for ask in book_asks}
    blocked = tuple(sorted(bid.order_id for bid in all_bids if bid.owner in sellers))
    book_bids = sorted((bid for bid in all_bids if bid.owner not in sellers), key=_bid_priority)

    fills: list[Fill] = []
    served: set[str] = set()
    volume = 0
    marginal_ask = 0
    b = a = 0
    bid_left = book_bids[0].quantity if book_bids else 0
    ask_left = book_asks[0].quantity if book_asks else 0
    while b < len(book_bids) and a < len(book_asks):
        bid, ask = book_bids[b], book_asks[a]
        if bid.limit_price < ask.limit_price:
            break
        quantity = min(bid_left, ask_left)
        fills.append(Fill(order_id=bid.order_id, offer_id=ask.offer_id, quantity=quantity))
        served.add(bid.owner)
        volume += quantity
        marginal_ask = ask.limit_price
        bid_left -= quantity
        ask_left -= quantity
        if bid_left == 0:
            b += 1
            bid_left = book_bids[b].quantity if b < len(book_bids) else 0
        if ask_left == 0:
            a += 1
            ask_left = book_asks[a].quantity if a < len(book_asks) else 0

    if volume == 0:
        return Clearing(
            price=None,
            volume=0,
            fills=(),
            demand_at_price=0,
            supply_at_price=0,
            self_match_blocked=blocked,
        )

    # The bids from position b on still want capacity (the first of them may be
    # partly filled) and are in priority order, so the first that counts is the
    # best. A bid left wanting counts when someone other than its owner was
    # served: the only buyer in a round is not bidding against itself.
    price = marginal_ask
    for bid in book_bids[b:]:
        if len(served) > 1 or bid.owner not in served:
            price = max(price, bid.limit_price)
            break

    return Clearing(
        price=price,
        volume=volume,
        fills=tuple(fills),
        demand_at_price=sum(bid.quantity for bid in book_bids if bid.limit_price >= price),
        supply_at_price=sum(ask.quantity for ask in book_asks if ask.limit_price <= price),
        self_match_blocked=blocked,
    )


# A Pool Instant buyer does not wait with the others, so a solo round trades
# only at a premium: this many basis points above the higher of the cheapest
# usable offer and the highest limit another account has waiting in the grade
# (instant_floor). Without it, a buyer could step an Instant order's limit up,
# a cancelled miss at a time, until it met the cheapest offer, and so take
# capacity that buyers who wait would have won, below what they bid.
INSTANT_PREMIUM_BPS = 1_000


def instant_floor(cheapest_ask_price: int, waiting_bid: int | None) -> int:
    """Return the lowest limit at which a solo (Instant) round may trade.

    The floor is ``INSTANT_PREMIUM_BPS`` above the higher of
    ``cheapest_ask_price`` (the cheapest usable offer in the round) and
    ``waiting_bid`` (the highest limit another account has waiting in the
    grade, or None), rounded up to a whole price. Both must be positive whole
    numbers. An order at or above the floor outbids ``waiting_bid`` by 10%.
    """
    if type(cheapest_ask_price) is not int or cheapest_ask_price <= 0:
        raise ValueError("cheapest_ask_price must be a positive whole number")
    if waiting_bid is not None and (type(waiting_bid) is not int or waiting_bid <= 0):
        raise ValueError("waiting_bid must be a positive whole number")
    base = max(cheapest_ask_price, waiting_bid or 0)
    return -(-base * (10_000 + INSTANT_PREMIUM_BPS) // 10_000)


def solo_clearing_price(bid_limit_price: int, marginal_ask_price: int) -> int:
    """Return the trade price for every fill of a solo (Instant) round.

    An Instant buyer does not wait for the minute's call auction, so every fill
    trades at the buyer's own limit price rather than the dearest offer used.
    Keeping this decision in one function lets the price rule (for example,
    switching to ``marginal_ask_price``) be changed in one place.
    """
    _ = marginal_ask_price
    return bid_limit_price


def clear_solo(bid: Bid, asks: Iterable[Ask], *, waiting_bid: int | None = None) -> Clearing:
    """Clear one Instant order against eligible offers in a solo round.

    Applies the same input validation, ask ranking, and self-match rule as
    ``clear``: if ``bid.owner`` also has an offer in ``asks``, the bid sits
    out and is reported in ``self_match_blocked``. Nothing trades when
    ``bid.limit_price`` is below ``instant_floor`` of the cheapest ask and
    ``waiting_bid`` (the highest limit another account has waiting in the
    grade, or None). Otherwise cheapest asks at or below ``bid.limit_price``
    fill first, and every fill trades at
    ``solo_clearing_price(bid.limit_price, marginal_ask)``.
    """
    all_asks = list(asks)
    _check_book([bid], all_asks)
    book_asks = sorted(all_asks, key=_ask_priority)

    sellers = {ask.owner for ask in book_asks}
    if bid.owner in sellers:
        return Clearing(
            price=None,
            volume=0,
            fills=(),
            demand_at_price=0,
            supply_at_price=0,
            self_match_blocked=(bid.order_id,),
        )

    no_trade = Clearing(
        price=None,
        volume=0,
        fills=(),
        demand_at_price=0,
        supply_at_price=0,
        self_match_blocked=(),
    )
    if not book_asks:
        return no_trade
    if bid.limit_price < instant_floor(book_asks[0].limit_price, waiting_bid):
        return no_trade

    fills: list[Fill] = []
    volume = 0
    marginal_ask = 0
    bid_left = bid.quantity
    for ask in book_asks:
        if bid_left == 0 or bid.limit_price < ask.limit_price:
            break
        quantity = min(bid_left, ask.quantity)
        fills.append(Fill(order_id=bid.order_id, offer_id=ask.offer_id, quantity=quantity))
        volume += quantity
        marginal_ask = ask.limit_price
        bid_left -= quantity

    price = solo_clearing_price(bid.limit_price, marginal_ask)
    return Clearing(
        price=price,
        volume=volume,
        fills=tuple(fills),
        demand_at_price=bid.quantity if bid.limit_price >= price else 0,
        supply_at_price=sum(ask.quantity for ask in book_asks if ask.limit_price <= price),
        self_match_blocked=(),
    )


def _bid_priority(bid: Bid) -> tuple[int, int, int, str]:
    return (-bid.limit_price, bid.deadline, bid.sequence, bid.order_id)


def _ask_priority(ask: Ask) -> tuple[int, int, str]:
    return (ask.limit_price, ask.sequence, ask.offer_id)


def _check_book(bids: list[Bid], asks: list[Ask]) -> None:
    order_ids = [bid.order_id for bid in bids]
    if len(set(order_ids)) != len(order_ids):
        raise ValueError("duplicate order_id in the book")
    offer_ids = [ask.offer_id for ask in asks]
    if len(set(offer_ids)) != len(offer_ids):
        raise ValueError("duplicate offer_id in the book")
    for bid in bids:
        if not (
            type(bid.limit_price) is int
            and type(bid.quantity) is int
            and type(bid.deadline) is int
            and type(bid.sequence) is int
        ):
            raise ValueError(f"order {bid.order_id} has a number that is not a whole number")
        if bid.quantity <= 0 or bid.limit_price <= 0:
            raise ValueError(f"order {bid.order_id} needs a positive quantity and limit price")
    for ask in asks:
        if not (type(ask.limit_price) is int and type(ask.quantity) is int and type(ask.sequence) is int):
            raise ValueError(f"offer {ask.offer_id} has a number that is not a whole number")
        if ask.quantity <= 0 or ask.limit_price <= 0:
            raise ValueError(f"offer {ask.offer_id} needs a positive quantity and limit price")
