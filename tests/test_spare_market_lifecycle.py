"""An order's life: named walks, then every reachable state checked for sense."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trusted_router.spare_market.lifecycle import (
    BOOK_STATUSES,
    MAX_ORDER_REQUESTS,
    LifecycleError,
    OrderState,
    OrderStatus,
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
        lambda: OrderState(OrderStatus.NEW, quantity=5, open=3, granted=3, done=0),
        lambda: OrderState(OrderStatus.NEW, quantity=5, open=-1, granted=0, done=0),
        lambda: OrderState(OrderStatus.PARTIALLY_FILLED, quantity=5, open=5, granted=-1, done=1),
        lambda: OrderState(OrderStatus.PARTIALLY_FILLED, quantity=5, open=5, granted=1, done=-1),
        lambda: OrderState(OrderStatus.NEW, quantity=-1, open=0, granted=0, done=0),
    ],
)
def test_impossible_steps_are_refused(attempt: object) -> None:
    with pytest.raises(LifecycleError):
        attempt()  # type: ignore[operator]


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
