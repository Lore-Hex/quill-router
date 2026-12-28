"""Conformance contract for the Pool rounds pause switch across every ``Store`` backend."""

from __future__ import annotations

from typing import Any

import pytest

from trusted_router.store_protocol import Store


def test_pool_rounds_pause_default_is_false(store: Store) -> None:
    paused = store.get_pool_rounds_paused()
    assert paused is False
    assert type(paused) is bool


def test_pool_rounds_pause_put_then_get_round_trips_and_overwrites(store: Store) -> None:
    try:
        store.put_pool_rounds_paused(True)
        first = store.get_pool_rounds_paused()
        assert first is True
        assert type(first) is bool

        store.put_pool_rounds_paused(False)
        second = store.get_pool_rounds_paused()
        assert second is False
        assert type(second) is bool

        store.put_pool_rounds_paused(True)
        third = store.get_pool_rounds_paused()
        assert third is True
        assert type(third) is bool
    finally:
        store.put_pool_rounds_paused(False)


def test_pool_rounds_pause_bad_value_raises_and_writes_nothing(store: Store) -> None:
    bad_values: list[Any] = [0, 1, -1, 1.0, "true", "false", "", None, [], {}]
    try:
        store.put_pool_rounds_paused(False)
        for bad in bad_values:
            with pytest.raises(ValueError):
                store.put_pool_rounds_paused(bad)
        assert store.get_pool_rounds_paused() is False

        store.put_pool_rounds_paused(True)
        for bad in bad_values:
            with pytest.raises(ValueError):
                store.put_pool_rounds_paused(bad)
        assert store.get_pool_rounds_paused() is True
    finally:
        store.put_pool_rounds_paused(False)


def test_pool_rounds_pause_is_isolated_from_pool_book_marks(
    store: Store,
    unique: str,
) -> None:
    try:
        store.put_pool_book_mark(unique, 7)
        assert store.get_pool_rounds_paused() is False

        store.put_pool_rounds_paused(True)
        assert store.get_pool_book_mark(unique) == 7
        assert store.get_pool_rounds_paused() is True

        store.put_pool_book_mark(unique, 12)
        assert store.get_pool_rounds_paused() is True
        assert store.get_pool_book_mark(unique) == 12
    finally:
        store.put_pool_rounds_paused(False)
