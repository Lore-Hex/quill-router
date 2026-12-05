"""An order's life: named walks, then every reachable state checked for sense."""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from fractions import Fraction
from itertools import product

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trusted_router.token_auction import lifecycle
from trusted_router.token_auction.lifecycle import (
    BOOK_STATUSES,
    MAX_OFFER_CONCURRENCY,
    MAX_ORDER_DEADLINE_SECONDS,
    MAX_ORDER_REQUESTS,
    MIN_ORDER_DEADLINE_SECONDS,
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    LifecycleError,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
    deadline_allowed,
    free_capacity,
    is_whole,
)


def working(quantity: int = 10) -> OrderState:
    return OrderState.received(quantity).funded()


def test_an_order_waits_outside_the_book_until_its_funds_are_held() -> None:
    order = OrderState.received(10)

    assert order.status is OrderStatus.PENDING_NEW
    assert order.status not in BOOK_STATUSES
    assert order.funded().status is OrderStatus.NEW


def test_an_unfunded_order_is_rejected_and_nothing_was_open() -> None:
    order = OrderState.received(10).rejected()

    assert (order.status, order.open, order.closed) == (OrderStatus.REJECTED, 0, 10)
    assert order.is_final


def test_fills_move_work_from_open_to_granted() -> None:
    order = working().filled(4)

    assert (order.status, order.open, order.granted) == (OrderStatus.PARTIALLY_FILLED, 6, 4)
    assert order.filled(6).status is OrderStatus.FILLED


def test_a_filled_order_is_final_only_when_everything_is_delivered() -> None:
    order = working().filled(10)

    assert not order.is_final
    assert not order.delivered(9).is_final
    assert order.delivered(10).is_final
    assert order.delivered(10).status is OrderStatus.FILLED


def test_a_delivery_never_changes_the_status() -> None:
    """The work was counted when it was granted, so finishing it moves no status."""
    partly, filled = working().filled(4), working().filled(10)

    assert partly.delivered(4).status is partly.status is OrderStatus.PARTIALLY_FILLED
    assert filled.delivered(10).status is filled.status is OrderStatus.FILLED
    assert filled.canceled().delivered(10).status is OrderStatus.CANCELED
    assert filled.expired().delivered(10).status is OrderStatus.EXPIRED


def test_work_a_provider_hands_back_returns_to_the_book() -> None:
    order = working().filled(10).handed_back(3)

    assert (order.status, order.open, order.granted) == (OrderStatus.PARTIALLY_FILLED, 3, 7)
    assert working().filled(4).handed_back(4).status is OrderStatus.NEW


def test_cancel_takes_open_work_out_at_once_and_lets_running_work_finish() -> None:
    order = working().filled(4).canceled()

    assert (order.status, order.open, order.granted, order.closed) == (OrderStatus.CANCELED, 0, 4, 6)
    assert not order.is_final
    finished = order.delivered(3).handed_back(1)
    assert (finished.done, finished.closed) == (3, 7)
    assert finished.is_final


def test_nothing_reopens_after_the_deadline() -> None:
    order = working().filled(10).expired().handed_back(10)

    assert (order.status, order.open, order.closed) == (OrderStatus.EXPIRED, 0, 10)


def test_a_buyer_can_cancel_before_the_hold_lands() -> None:
    assert OrderState.received(5).canceled().status is OrderStatus.CANCELED


@pytest.mark.parametrize(
    "attempt",
    [
        lambda: OrderState.received(0),
        lambda: OrderState.received(5).filled(1),
        lambda: OrderState.received(5).expired(),
        lambda: working(5).funded(),
        lambda: working(5).rejected(),
        lambda: working(5).filled(6),
        lambda: working(5).filled(0),
        lambda: working(5).filled(-1),
        lambda: working(5).delivered(1),
        lambda: working(5).handed_back(1),
        lambda: working(5).filled(2).delivered(0),
        lambda: working(5).filled(2).delivered(-1),
        lambda: working(5).filled(2).handed_back(0),
        lambda: working(5).filled(2).handed_back(-1),
        lambda: working(5).filled(2).canceled().delivered(0),
        lambda: working(5).filled(2).canceled().handed_back(0),
        lambda: working(5).filled(5).delivered(5).canceled(),
        lambda: working(5).canceled().canceled(),
        lambda: working(5).canceled().filled(1),
    ],
)
def test_impossible_steps_are_refused(attempt: object) -> None:
    with pytest.raises(LifecycleError):
        attempt()  # type: ignore[operator]


@pytest.mark.parametrize("step", ["delivered", "handed_back"])
def test_no_work_finishes_or_comes_back_on_an_order_that_never_entered_the_book(step: str) -> None:
    """The refusal names the status the order is in."""
    with pytest.raises(LifecycleError, match="not allowed while the order is pending_new"):
        getattr(OrderState.received(5), step)(1)
    with pytest.raises(LifecycleError, match="not allowed while the order is rejected"):
        getattr(OrderState.received(5).rejected(), step)(1)


def test_a_filled_order_takes_no_more_fills() -> None:
    """Refused for its status, before its quantities are looked at."""
    with pytest.raises(LifecycleError, match="not allowed while the order is filled"):
        working(5).filled(5).filled(1)


@pytest.mark.parametrize(
    ("status", "open_"),
    [("filled", 0), ("rejected", 0), ("canceled", 0), ("new", 1), ("no_such_status", 0), (None, 0)],
)
def test_a_status_is_the_enum_member_not_its_name(status: object, open_: int) -> None:
    """A row read from the database carries its status as text. Text equals
    the member without being it, so it is refused, not half understood: each
    of these would otherwise be accepted."""
    with pytest.raises(LifecycleError, match="OrderStatus"):
        OrderState(status, quantity=1, open=open_, granted=0, done=0)  # type: ignore[arg-type]


@pytest.mark.parametrize("stand_in", [1.0, True])
@pytest.mark.parametrize("place", ["quantity", "open", "granted", "done"])
def test_an_orders_quantities_are_whole_numbers(place: str, stand_in: object) -> None:
    """A float that equals one, or True, in any one place. The quantities
    would otherwise add up, so nothing else refuses the order."""
    counts: dict[str, object] = {"quantity": 2, "open": 1, "granted": 1, "done": 0}
    if place == "quantity":
        counts = {"quantity": stand_in, "open": 1, "granted": 0, "done": 0}
    elif place == "done":
        counts = {"quantity": 2, "open": 1, "granted": 0, "done": stand_in}
    else:
        counts[place] = stand_in
    status = OrderStatus.NEW if place == "quantity" else OrderStatus.PARTIALLY_FILLED

    with pytest.raises(LifecycleError, match="quantities are whole numbers"):
        OrderState(status, **counts)  # type: ignore[arg-type]


@pytest.mark.parametrize("quantity", [1.0, True])
@pytest.mark.parametrize("step", ["filled", "delivered", "handed_back"])
def test_a_step_moves_a_whole_number_of_units(step: str, quantity: object) -> None:
    order = working(5) if step == "filled" else working(5).filled(3)

    with pytest.raises(LifecycleError, match="quantity must be a whole number"):
        getattr(order, step)(quantity)


def test_a_whole_number_is_an_int_and_nothing_that_only_equals_one() -> None:
    assert is_whole(0) and is_whole(-3, 10**30)
    for stand_in in (1.0, True, False, "1", None, Fraction(2), Decimal(1)):
        assert not is_whole(stand_in)
    assert not is_whole(1, 2.0) and not is_whole(2.0, 1)


def test_a_refused_step_is_a_value_error() -> None:
    """Callers that check input catch ValueError, and a step that is not
    allowed is bad input."""
    assert issubclass(LifecycleError, ValueError)
    with pytest.raises(ValueError, match="not allowed while the order is pending_new"):
        OrderState.received(1).filled(1)


@pytest.mark.parametrize("statuses", [OrderStatus, OfferStatus, GrantStatus, OnDeadline])
def test_a_status_is_also_the_text_the_database_stores(statuses: type) -> None:
    """Each member is a str equal to its value, so it can be written to a
    column and compared with what comes back."""
    for member in statuses:
        assert isinstance(member, str)
        assert member == member.value
        assert f"{member}" == member.value


def test_on_deadline_choices_are_cancel_and_spot() -> None:
    assert {choice.value for choice in OnDeadline} == {"cancel", "spot"}
    assert OnDeadline.CANCEL == "cancel"
    assert OnDeadline.SPOT == "spot"


def test_offer_paused_for_errors_constant() -> None:
    assert OFFER_PAUSED_FOR_ERRORS == "errors"


def test_deadline_bounds_and_validator_edges() -> None:
    assert MIN_ORDER_DEADLINE_SECONDS == 60
    assert MAX_ORDER_DEADLINE_SECONDS == 31 * 24 * 3600

    for seconds in (
        MIN_ORDER_DEADLINE_SECONDS,
        MIN_ORDER_DEADLINE_SECONDS + 1,
        3600,
        MAX_ORDER_DEADLINE_SECONDS - 1,
        MAX_ORDER_DEADLINE_SECONDS,
    ):
        assert deadline_allowed(seconds)

    for seconds in (
        -60,
        -1,
        0,
        MIN_ORDER_DEADLINE_SECONDS - 1,
        MAX_ORDER_DEADLINE_SECONDS + 1,
    ):
        assert not deadline_allowed(seconds)

    for bad in (60.0, float(MAX_ORDER_DEADLINE_SECONDS), "60", None, True, False):
        with pytest.raises(ValueError, match="whole number"):
            deadline_allowed(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize(
    ("name", "call"),
    [
        (
            "OrderState.quantity",
            lambda f: OrderState(OrderStatus.NEW, quantity=f, open=int(f), granted=0, done=0),
        ),
        (
            "OrderState.open",
            lambda f: OrderState(
                OrderStatus.PARTIALLY_FILLED if f else OrderStatus.FILLED,
                quantity=2 if f else 1,
                open=f,
                granted=1,
                done=0,
            ),
        ),
        (
            "OrderState.granted",
            lambda f: OrderState(
                OrderStatus.PARTIALLY_FILLED if f else OrderStatus.NEW,
                quantity=2 if f else 1,
                open=1,
                granted=f,
                done=0,
            ),
        ),
        (
            "OrderState.done",
            lambda f: OrderState(
                OrderStatus.PARTIALLY_FILLED if f else OrderStatus.NEW,
                quantity=2 if f else 1,
                open=1,
                granted=0,
                done=f,
            ),
        ),
        ("OrderState.received", lambda f: OrderState.received(f)),
        ("OrderState.filled", lambda f: working(5).filled(f)),
        ("OrderState.delivered", lambda f: working(5).filled(3).delivered(f)),
        ("OrderState.handed_back", lambda f: working(5).filled(3).handed_back(f)),
        ("free_capacity.max_concurrency", lambda f: free_capacity(f, 0)),
        ("free_capacity.in_flight", lambda f: free_capacity(1, f)),
        ("deadline_allowed.seconds", lambda f: deadline_allowed(f)),
    ],
    ids=lambda item: item if isinstance(item, str) else "",
)
def test_booleans_are_refused_for_every_numeric_argument(name: str, call: object, flag: bool) -> None:
    expected = LifecycleError if name.startswith("OrderState") else ValueError
    with pytest.raises(expected, match="whole number"):
        call(flag)  # type: ignore[operator]


def test_an_order_state_is_never_changed_in_place() -> None:
    """Every step returns a new state, so a state read once stays what it
    was. It has no per-instance dictionary to hang anything else on."""
    state = working()

    with pytest.raises(dataclasses.FrozenInstanceError):
        state.open = 0  # type: ignore[misc]
    assert not hasattr(state, "__dict__")


@pytest.mark.parametrize(
    ("open_", "granted", "done", "message"),
    [
        (0, 3, 3, "more than it asked for"),
        (0, -1, 1, "cannot give up more work"),
        (0, 1, -1, "cannot give up more work"),
        (-1, 0, 0, "cannot give up more work"),
    ],
)
def test_quantities_that_do_not_add_up_are_refused_for_that_reason(
    open_: int, granted: int, done: int, message: str
) -> None:
    """A canceled order may hold any granted and done work, so nothing else is
    wrong with these."""
    with pytest.raises(LifecycleError, match=message):
        OrderState(OrderStatus.CANCELED, quantity=5, open=open_, granted=granted, done=done)


@pytest.mark.parametrize("quantity", [0, -1])
def test_an_order_without_a_positive_quantity_is_refused_for_that_reason(quantity: int) -> None:
    with pytest.raises(LifecycleError, match="positive quantity"):
        OrderState(OrderStatus.NEW, quantity=quantity, open=0, granted=0, done=0)


def test_an_order_holds_at_most_the_largest_number_of_requests() -> None:
    assert OrderState.received(MAX_ORDER_REQUESTS).open == MAX_ORDER_REQUESTS

    with pytest.raises(LifecycleError, match="MAX_ORDER_REQUESTS"):
        OrderState.received(MAX_ORDER_REQUESTS + 1)


def test_an_order_with_open_work_is_not_final_when_its_running_work_ends() -> None:
    """So its hold stays: the next round can fill the rest. The hold is
    released when the order is final, not when a grant settles."""
    funded = working(2)
    half_done = funded.filled(1).delivered(1)

    assert not funded.is_final
    assert half_done.status is OrderStatus.PARTIALLY_FILLED
    assert (half_done.open, half_done.granted, half_done.done) == (1, 0, 1)
    assert not half_done.is_final
    assert half_done.filled(1).delivered(1).is_final
    assert half_done.canceled().is_final


@pytest.mark.parametrize("end", ["canceled", "expired"])
def test_an_ended_order_is_final_once_none_of_its_work_is_granted(end: str) -> None:
    """Its hold is released then. An order that ends with nothing granted is
    final at once; one that ends with work granted is final when the last of
    that work is delivered or handed back."""
    assert getattr(working(3), end)().is_final

    granted = getattr(working(3).filled(2), end)()
    assert not granted.is_final
    assert not granted.delivered(1).is_final
    assert not granted.handed_back(1).is_final
    assert granted.delivered(1).handed_back(1).is_final
    assert granted.delivered(2).is_final
    assert granted.handed_back(2).is_final


def reachable_order_states(largest: int) -> set[tuple[str, int, int, int, int]]:
    """Every state the steps can reach for orders of up to ``largest`` units."""
    seen: set[OrderState] = set()
    frontier = [OrderState.received(quantity) for quantity in range(1, largest + 1)]
    while frontier:
        state = frontier.pop()
        if state in seen:
            continue
        seen.add(state)
        for step in ("funded", "rejected", "canceled", "expired"):
            try:
                frontier.append(getattr(state, step)())
            except LifecycleError:
                pass
        for step, amount in product(("filled", "delivered", "handed_back"), range(1, largest + 1)):
            try:
                frontier.append(getattr(state, step)(amount))
            except LifecycleError:
                pass
    return {(s.status.value, s.quantity, s.open, s.granted, s.done) for s in seen}


def test_an_order_can_be_built_only_in_a_state_its_steps_can_reach() -> None:
    """Every combination of status and quantities up to eight units is tried.
    The schema test holds the table to the same set, up to three."""
    largest = 8
    amounts = range(largest + 1)

    built = set()
    for status, quantity, open_, granted, done in product(
        OrderStatus, range(1, largest + 1), amounts, amounts, amounts
    ):
        try:
            state = OrderState(status, quantity=quantity, open=open_, granted=granted, done=done)
        except LifecycleError:
            continue
        built.add((status.value, quantity, open_, granted, done))
        assert not (state.is_final and state.open), "a final order has no open work"

    assert built == reachable_order_states(largest)
    assert len(built) == 508


@pytest.mark.parametrize(
    ("status", "open_", "granted", "done"),
    [
        (OrderStatus.FILLED, 1, 0, 0),
        (OrderStatus.NEW, 0, 0, 1),
        (OrderStatus.PENDING_NEW, 0, 0, 0),
        (OrderStatus.PARTIALLY_FILLED, 1, 0, 0),
        (OrderStatus.REJECTED, 0, 0, 1),
        (OrderStatus.CANCELED, 1, 0, 0),
        (OrderStatus.EXPIRED, 1, 0, 0),
    ],
)
def test_a_status_that_contradicts_the_quantities_is_refused(
    status: OrderStatus, open_: int, granted: int, done: int
) -> None:
    """A filled order built with open work would count as final and lose its
    hold; a new order built with finished work would never be final."""
    with pytest.raises(LifecycleError, match="cannot hold these quantities"):
        OrderState(status, quantity=1, open=open_, granted=granted, done=done)


def test_an_offer_brings_what_it_can_still_take_on() -> None:
    assert free_capacity(64, 0) == 64
    assert free_capacity(64, 60) == 4
    assert free_capacity(64, 64) == 0
    assert free_capacity(MAX_OFFER_CONCURRENCY, 0) == MAX_OFFER_CONCURRENCY
    assert free_capacity(MAX_OFFER_CONCURRENCY, MAX_OFFER_CONCURRENCY) == 0


def test_an_offer_lowered_below_what_is_running_has_nothing_free() -> None:
    assert free_capacity(8, 20) == 0
    assert free_capacity(0, MAX_OFFER_CONCURRENCY) == 0


@pytest.mark.parametrize(
    ("max_concurrency", "in_flight", "message"),
    [
        (-1, 0, "ceiling"),
        (MAX_OFFER_CONCURRENCY + 1, 0, "ceiling"),
        (0, -1, "in_flight"),
        (0, MAX_OFFER_CONCURRENCY + 1, "in_flight"),
    ],
)
def test_an_offers_capacity_outside_the_bounds_is_refused(
    max_concurrency: int, in_flight: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        free_capacity(max_concurrency, in_flight)


@pytest.mark.parametrize(
    ("max_concurrency", "in_flight"), [(8.0, 0), (8, 0.0), (True, 0), (8, True)]
)
def test_an_offers_capacity_is_counted_in_whole_requests(max_concurrency: object, in_flight: object) -> None:
    with pytest.raises(ValueError, match="whole numbers"):
        free_capacity(max_concurrency, in_flight)  # type: ignore[arg-type]


def test_an_order_and_an_offer_are_each_held_to_their_own_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two bounds are the same number today. Each is still its own rule:
    lower one, and the other side is not affected."""
    monkeypatch.setattr(lifecycle, "MAX_ORDER_REQUESTS", 5)
    assert free_capacity(6, 6) == 0
    with pytest.raises(LifecycleError, match="MAX_ORDER_REQUESTS"):
        OrderState.received(6)
    monkeypatch.undo()

    monkeypatch.setattr(lifecycle, "MAX_OFFER_CONCURRENCY", 5)
    assert OrderState.received(6).open == 6
    with pytest.raises(ValueError, match="ceiling"):
        free_capacity(6, 0)
    with pytest.raises(ValueError, match="in_flight"):
        free_capacity(0, 6)


STEPS = st.lists(
    st.tuples(
        st.sampled_from(
            ["funded", "rejected", "filled", "delivered", "handed_back", "canceled", "expired"]
        ),
        st.integers(-1, 6),
    ),
    max_size=30,
)


def _apply(order: OrderState, step: str, quantity: int) -> OrderState:
    if step in ("filled", "delivered", "handed_back"):
        return getattr(order, step)(quantity)  # type: ignore[no-any-return]
    return getattr(order, step)()  # type: ignore[no-any-return]


_BOOK = (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
_ENDED = (OrderStatus.CANCELED, OrderStatus.EXPIRED)


def _permitted(before: OrderState, step: str, amount: int) -> bool:
    """Whether the rules allow a step, written out apart from the model."""
    status = before.status
    finished = status is OrderStatus.REJECTED or (status in (OrderStatus.FILLED, *_ENDED) and before.granted == 0)
    match step:
        case "funded" | "rejected":
            return status is OrderStatus.PENDING_NEW
        case "filled":
            return status in _BOOK and 1 <= amount <= before.open
        case "delivered" | "handed_back":
            return status in (*_BOOK, OrderStatus.FILLED, *_ENDED) and 1 <= amount <= before.granted
        case "canceled":
            return status in (OrderStatus.PENDING_NEW, *_BOOK, OrderStatus.FILLED) and not finished
        case _:
            return status in (*_BOOK, OrderStatus.FILLED) and not finished


def _moved(before: OrderState, step: str, amount: int) -> tuple[int, int, int, int]:
    """Where a step leaves the units (open, granted, done, closed), written out
    apart from the model so the model cannot agree with itself."""
    open_, granted, done, closed = before.open, before.granted, before.done, before.closed
    ended = before.status in (OrderStatus.CANCELED, OrderStatus.EXPIRED)
    match step:
        case "funded":
            return open_, granted, done, closed
        case "rejected" | "canceled" | "expired":
            return 0, granted, done, closed + open_
        case "filled":
            return open_ - amount, granted + amount, done, closed
        case "delivered":
            return open_, granted - amount, done + amount, closed
        case "handed_back" if ended:
            return open_, granted - amount, done, closed + amount
        case _:
            return open_ + amount, granted - amount, done, closed


@given(st.integers(1, 12), STEPS)
def test_every_reachable_state_accounts_for_every_unit(quantity: int, steps: list[tuple[str, int]]) -> None:
    order = OrderState.received(quantity)
    for step, amount in steps:
        before = order
        if not _permitted(before, step, amount):
            with pytest.raises(LifecycleError):
                _apply(before, step, amount)
            continue
        order = _apply(before, step, amount)

        assert not before.is_final, "a finished order accepted another step"
        assert order.quantity == quantity
        assert (order.open, order.granted, order.done, order.closed) == _moved(before, step, amount)
        assert min(order.open, order.granted, order.done, order.closed) >= 0
        match order.status:
            case OrderStatus.PENDING_NEW | OrderStatus.NEW:
                assert order.open == quantity
            case OrderStatus.PARTIALLY_FILLED:
                assert 0 < order.open < quantity and order.closed == 0
            case OrderStatus.FILLED:
                assert order.open == 0 and order.closed == 0
            case _:
                assert order.open == 0
        if order.status in BOOK_STATUSES:
            assert order.open > 0, "an order in the book has work to fill"


@given(st.integers(1, 12), STEPS)
def test_delivered_work_is_never_taken_back(quantity: int, steps: list[tuple[str, int]]) -> None:
    order = OrderState.received(quantity)
    most_done = 0
    for step, amount in steps:
        try:
            order = _apply(order, step, amount)
        except LifecycleError:
            continue
        assert order.done >= most_done
        most_done = order.done
