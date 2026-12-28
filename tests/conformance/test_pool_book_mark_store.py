"""Conformance contract for Pool book marks across every ``Store`` backend."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from trusted_router.store_protocol import Store


def _distinct_book_id(book_id: str) -> str:
    other = uuid.uuid4().hex[:12]
    while other == book_id:
        other = uuid.uuid4().hex[:12]
    return other


def test_pool_book_mark_missing_returns_none(store: Store, unique: str) -> None:
    assert store.get_pool_book_mark(unique) is None


def test_pool_book_mark_put_then_get_round_trips(store: Store, unique: str) -> None:
    store.put_pool_book_mark(unique, 0)
    zero = store.get_pool_book_mark(unique)
    assert zero == 0
    assert type(zero) is int

    store.put_pool_book_mark(unique, 42)
    forty_two = store.get_pool_book_mark(unique)
    assert forty_two == 42
    assert type(forty_two) is int


def test_pool_book_mark_second_put_overwrites_including_smaller(
    store: Store,
    unique: str,
) -> None:
    store.put_pool_book_mark(unique, 10)
    assert store.get_pool_book_mark(unique) == 10

    store.put_pool_book_mark(unique, 25)
    assert store.get_pool_book_mark(unique) == 25

    store.put_pool_book_mark(unique, 3)
    assert store.get_pool_book_mark(unique) == 3

    store.put_pool_book_mark(unique, 0)
    assert store.get_pool_book_mark(unique) == 0


def test_pool_book_mark_two_books_are_isolated(store: Store, unique: str) -> None:
    other = _distinct_book_id(unique)

    store.put_pool_book_mark(unique, 7)
    assert store.get_pool_book_mark(other) is None

    store.put_pool_book_mark(other, 19)
    assert store.get_pool_book_mark(unique) == 7
    assert store.get_pool_book_mark(other) == 19

    store.put_pool_book_mark(other, 2)
    assert store.get_pool_book_mark(unique) == 7
    assert store.get_pool_book_mark(other) == 2


def test_pool_book_mark_bad_book_id_raises_and_writes_nothing(
    store: Store,
    unique: str,
) -> None:
    bad_ids: list[Any] = [
        "",
        "abc",
        "0123456789abc",
        "0123456789AB",
        "0123456789ag",
        f"{unique}\n",
        f" {unique}",
        None,
        123456789012,
    ]
    for bad_id in bad_ids:
        with pytest.raises(ValueError):
            store.get_pool_book_mark(bad_id)
        with pytest.raises(ValueError):
            store.put_pool_book_mark(bad_id, 1)

    assert store.get_pool_book_mark(unique) is None


def test_pool_book_mark_bad_mark_raises_and_writes_nothing(
    store: Store,
    unique: str,
) -> None:
    bad_marks: list[Any] = [-1, -100, True, False, 1.5, 1.0, "1", None]
    for bad_mark in bad_marks:
        with pytest.raises(ValueError):
            store.put_pool_book_mark(unique, bad_mark)
    assert store.get_pool_book_mark(unique) is None

    store.put_pool_book_mark(unique, 5)
    assert store.get_pool_book_mark(unique) == 5
    for bad_mark in bad_marks:
        with pytest.raises(ValueError):
            store.put_pool_book_mark(unique, bad_mark)
    assert store.get_pool_book_mark(unique) == 5
