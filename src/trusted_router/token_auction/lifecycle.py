"""What can happen to an order, and what it is called at each point.

Statuses use the names an exchange uses (FIX OrdStatus), so a buyer who has
traded anywhere reads them correctly. One thing differs from a securities
exchange: a fill here is a promise of work, not a finished trade. So the
quantity of an order is split four ways and every unit is in exactly one place:

* ``open``: resting in the book, waiting for capacity at its price;
* ``granted``: matched to a provider and not yet delivered or handed back;
* ``done``: delivered and charged;
* closed: whatever is left, removed without being delivered.

A grant the provider fails to deliver goes back to ``open`` while the order is
still working, which is why FILLED can step back to PARTIALLY_FILLED. Once an
order is canceled or expired nothing reopens: work already granted may finish
and is charged; work handed back is closed.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from enum import StrEnum


class OrderStatus(StrEnum):
    PENDING_NEW = "pending_new"
    NEW = "new"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"


class OfferStatus(StrEnum):
    """LIVE offers are in the book. A provider pauses and resumes its own
    offer. The exchange also pauses an offer (with ``OFFER_PAUSED_FOR_ERRORS``)
    when the provider answers with overload errors, tells the provider, and
    only the provider turns it on again; going live clears the cause.
    SUSPENDED is the exchange's own decision, which the provider cannot lift."""

    LIVE = "live"
    PAUSED = "paused"
    SUSPENDED = "suspended"
    WITHDRAWN = "withdrawn"


# Cause recorded on a paused offer the exchange switched off after overload errors.
OFFER_PAUSED_FOR_ERRORS = "errors"


class GrantStatus(StrEnum):
    """A grant is a fill waiting to be run: offered, claimed by a gateway, then
    settled with what was delivered, or lapsed if nobody ran it in time."""

    OFFERED = "offered"
    CLAIMED = "claimed"
    SETTLED = "settled"
    LAPSED = "lapsed"


class OnDeadline(StrEnum):
    """What happens to work still open at the deadline: SPOT runs it at the
    router's ordinary price for the grade, and has to keep the work in
    confidential compute; CANCEL drops it."""

    CANCEL = "cancel"
    SPOT = "spot"


# Statuses whose open quantity the auction may fill.
BOOK_STATUSES = frozenset({OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED})
# Statuses of an order that can still be filled: in the book or waiting for its hold.
OPEN_ORDER_STATUSES = BOOK_STATUSES | {OrderStatus.PENDING_NEW}
_WORKING = BOOK_STATUSES | {OrderStatus.FILLED}
_ENDED = frozenset({OrderStatus.CANCELED, OrderStatus.EXPIRED})

# The most requests one order holds. The schema repeats the bound.
MAX_ORDER_REQUESTS = 1_000_000

# The most requests one offer can hold in flight at once (offered grants as
# well as claimed ones, until they settle or lapse). The schema repeats the bound.
MAX_OFFER_CONCURRENCY = 1_000_000

# An order's deadline runs from the next round (one minute) to 31 days out.
# The schema repeats the upper bound and leaves the floor to the service.
MIN_ORDER_DEADLINE_SECONDS = 60
MAX_ORDER_DEADLINE_SECONDS = 31 * 24 * 3600


class LifecycleError(ValueError):
    """The transition is not allowed from the order's current state."""


def is_whole(*numbers: object) -> bool:
    """True when every argument is an int. A bool is not one here (True would
    count as one unit), and neither is a float, even 2.0: every count and
    amount in the market is exact."""
    return all(type(number) is int for number in numbers)


@dataclass(frozen=True, slots=True)
class OrderState:
    status: OrderStatus
    quantity: int
    open: int
    granted: int
    done: int

    def __post_init__(self) -> None:
        if not isinstance(self.status, OrderStatus):
            raise LifecycleError("an order's status is an OrderStatus, not its name")
        if not is_whole(self.quantity, self.open, self.granted, self.done):
            raise LifecycleError("an order's quantities are whole numbers")
        if self.quantity <= 0:
            raise LifecycleError("an order needs a positive quantity")
        if self.quantity > MAX_ORDER_REQUESTS:
            raise LifecycleError("an order holds at most MAX_ORDER_REQUESTS requests")
        if min(self.open, self.granted, self.done) < 0:
            raise LifecycleError("an order cannot give up more work than it has in that place")
        if self.open + self.granted + self.done > self.quantity:
            raise LifecycleError("an order cannot hold more than it asked for")
        if not self._status_fits():
            raise LifecycleError(f"a {self.status.value} order cannot hold these quantities")

    def _status_fits(self) -> bool:
        """What each status says about the quantities. The schema repeats the
        rule, so an order can be built in exactly the states its table stores,
        which are the states the steps below can reach."""
        if self.status in (OrderStatus.PENDING_NEW, OrderStatus.NEW):
            return self.open == self.quantity
        if self.status is OrderStatus.PARTIALLY_FILLED:
            return 0 < self.open < self.quantity and self.closed == 0
        if self.status is OrderStatus.FILLED:
            return self.open == 0 and self.closed == 0
        if self.status is OrderStatus.REJECTED:
            return self.open == self.granted == self.done == 0
        return self.open == 0

    @property
    def closed(self) -> int:
        """Units removed without being delivered."""
        return self.quantity - self.open - self.granted - self.done

    @property
    def is_final(self) -> bool:
        """True once nothing more can happen to the order: it was rejected, or it
        ended or filled and none of its work is still granted. The release of
        its hold is written then and not before: an order with open work still
        needs it. It is written for every final order. A refused hold is
        recorded on its outbox row: the order becomes rejected only if it was
        still pending and stays canceled if it was canceled meanwhile. Where
        the hold was refused the release moves no money, and where a hold lands
        after a cancel the release returns it."""
        if self.status is OrderStatus.REJECTED:
            return True
        return self.status in _ENDED | {OrderStatus.FILLED} and self.granted == 0

    @classmethod
    def received(cls, quantity: int) -> OrderState:
        """A new order, not yet in the book: its funds are not held yet."""
        return cls(status=OrderStatus.PENDING_NEW, quantity=quantity, open=quantity, granted=0, done=0)

    def funded(self) -> OrderState:
        """The hold succeeded; the order enters the book."""
        self._require(OrderStatus.PENDING_NEW)
        return dataclasses.replace(self, status=OrderStatus.NEW)

    def rejected(self) -> OrderState:
        """The order never entered the book (failed validation or funding)."""
        self._require(OrderStatus.PENDING_NEW)
        return dataclasses.replace(self, status=OrderStatus.REJECTED, open=0)

    def filled(self, quantity: int) -> OrderState:
        """The auction granted ``quantity`` units to a provider."""
        self._require(*BOOK_STATUSES)
        self._positive(quantity)
        return self._working(open=self.open - quantity, granted=self.granted + quantity)

    def delivered(self, quantity: int) -> OrderState:
        """Granted work finished and was charged. Allowed after cancel or expiry.
        The status stays as it is: the work was counted when it was granted."""
        self._require(*_WORKING, *_ENDED)
        self._positive(quantity)
        return dataclasses.replace(self, granted=self.granted - quantity, done=self.done + quantity)

    def handed_back(self, quantity: int) -> OrderState:
        """Granted work came back undelivered: the provider failed or its lease lapsed."""
        self._require(*_WORKING, *_ENDED)
        self._positive(quantity)
        if self.status in _ENDED:
            return dataclasses.replace(self, granted=self.granted - quantity)
        return self._working(open=self.open + quantity, granted=self.granted - quantity)

    def canceled(self) -> OrderState:
        """The buyer withdrew the order. Open work leaves the book at once."""
        return self._end(OrderStatus.CANCELED, OrderStatus.PENDING_NEW)

    def expired(self) -> OrderState:
        """The deadline passed with work still open or granted."""
        return self._end(OrderStatus.EXPIRED)

    def _end(self, status: OrderStatus, *also_from: OrderStatus) -> OrderState:
        self._require(*_WORKING, *also_from)
        if self.is_final:
            raise LifecycleError("the order is already complete")
        return dataclasses.replace(self, status=status, open=0)

    def _working(self, *, open: int, granted: int) -> OrderState:
        """A working order with this much open and granted, under the status that fits."""
        if granted + self.done == 0:
            status = OrderStatus.NEW
        elif open > 0:
            status = OrderStatus.PARTIALLY_FILLED
        else:
            status = OrderStatus.FILLED
        return dataclasses.replace(self, status=status, open=open, granted=granted)

    def _require(self, *statuses: OrderStatus) -> None:
        if self.status not in statuses:
            raise LifecycleError(f"not allowed while the order is {self.status.value}")

    @staticmethod
    def _positive(quantity: int) -> None:
        if not is_whole(quantity):
            raise LifecycleError("quantity must be a whole number")
        if quantity <= 0:
            raise LifecycleError("quantity must be positive")


def deadline_allowed(seconds: int) -> bool:
    """Whether an order deadline ``seconds`` from now is inside the allowed
    window (one minute to 31 days)."""
    if not is_whole(seconds):
        raise ValueError("a deadline lifetime is a whole number of seconds")
    return MIN_ORDER_DEADLINE_SECONDS <= seconds <= MAX_ORDER_DEADLINE_SECONDS


def free_capacity(max_concurrency: int, in_flight: int) -> int:
    """How many more requests an offer can take on: what it brings to a round.

    ``in_flight`` counts work granted to the offer and not yet settled or
    lapsed, offered grants as well as claimed ones: capacity is reserved when
    a round grants it and returned when the grant settles or lapses. A provider
    can lower its ceiling below ``in_flight``, so the answer can be zero. An
    offer with nothing free stays out of the round.
    """
    if not is_whole(max_concurrency, in_flight):
        raise ValueError("an offer's ceiling and its in_flight count are whole numbers")
    if not 0 <= max_concurrency <= MAX_OFFER_CONCURRENCY:
        raise ValueError("an offer's ceiling is between zero and MAX_OFFER_CONCURRENCY")
    if not 0 <= in_flight <= MAX_OFFER_CONCURRENCY:
        raise ValueError("an offer's in_flight count is between zero and MAX_OFFER_CONCURRENCY")
    return max(0, max_concurrency - in_flight)
