"""Reconciliation evidence must be complete. No write interface is available here."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from trusted_router.sealed_budget import Budget
from trusted_router.sealed_pending import PendingRow, read_pending

_PT = SimpleNamespace(STRING=object(), INT64=object(), TIMESTAMP=object())
_BUDGET = Budget("1" * 64, "2" * 64, "3" * 64, "batch_" + "4" * 32, 2, 9)
_ROW = ("5" * 64, "example-auth", "sbc-" + "6" * 32)


class Reader:
    def __init__(self, rows):
        self.calls = []
        self.rows = rows

    def execute_sql(self, sql, *, params, param_types):
        self.calls.append((sql, params, param_types))
        return iter(self.rows)


def _read(reader, **changes):
    terms = dict(
        budget=_BUDGET, workspace="test-workspace", index=1, generation=23, expires_at=123456789,
        provider="example-provider", model_id="example/model",
    )
    return read_pending(reader, _PT, **(terms | changes))


def test_pending_row_is_read_once_without_revealing_bindings():
    reader = Reader([_ROW])
    result = _read(reader)
    assert result == PendingRow(reference=_ROW[0], authorization=_ROW[1], reservation=_ROW[2])
    assert all(v not in repr(result) for v in _ROW)
    (sql, params, types), = reader.calls
    assert set(params) == set(types)
    assert all(value not in sql and value in params.values() for value in (
        _BUDGET.owner, _BUDGET.batch, _BUDGET.run_id, _BUDGET.authority, "example-provider",
        "example/model", "test-workspace",
    ))


@pytest.mark.parametrize("rows", [
    [], [_ROW, _ROW], [_ROW[:2]], [(*_ROW, None)],
    [("a" * 63, *_ROW[1:])], [(None, *_ROW[1:])],
    [(_ROW[0], "", _ROW[2])], [(_ROW[0], True, _ROW[2])],
    [(*_ROW[:2], "other")], [(*_ROW[:2], None)],
])
def test_malformed_or_ambiguous_evidence(rows):
    assert _read(Reader(rows)) is None


@pytest.mark.parametrize("changes", [
    {"index": True}, {"index": -1}, {"index": _BUDGET.count},
    {"generation": True}, {"generation": 0}, {"generation": 1 << 63},
    {"expires_at": True}, {"expires_at": 0}, {"expires_at": 253402300800},
    {"workspace": ""}, {"workspace": "wrong owner"}, {"provider": "a\nb"},
    {"model_id": ""}, {"model_id": "a" * 257}, {"provider": "a" * 65},
    {"budget": None}, {"budget": replace(_BUDGET, count=61)},
    {"budget": replace(_BUDGET, per_item_maximum=(1 << 53) + 1)},
    {"budget": replace(_BUDGET, authority="1")},
    {"budget": replace(_BUDGET, authority="0" * 64)},
    {"budget": replace(_BUDGET, owner="0" * 64)},
    {"budget": replace(_BUDGET, run_id="0" * 64)},
    {"budget": replace(_BUDGET, per_item_maximum=(1 << 52) + 1)},
])
def test_invalid_inputs_do_not_query(changes):
    reader = Reader([_ROW])
    assert _read(reader, **changes) is None
    assert not reader.calls


def test_total_ceiling_is_inclusive():
    assert _read(Reader([_ROW]), budget=replace(_BUDGET, per_item_maximum=1 << 52)) is not None
