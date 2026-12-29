"""tr_reservation_open_by_expiry on the native GoogleSQL emulator.

Verifies that the null-filtered index over (open_shard, open_expires_at) holds
exactly the open reservations across sixteen shards, drops rows on settle,
moves rows when expires_at is pushed back, and matches tr_reservation_by_expiry
for settled = false with null-expiry rows sorted last instead of first.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.cloud.spanner_v1 import KeyRange, KeySet, param_types

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

OPEN_SHARDS = 16
OLD_INDEX = "tr_reservation_by_expiry"
NEW_INDEX = "tr_reservation_open_by_expiry"
MAX_TIMESTAMP_RFC3339 = "9999-12-31T23:59:59.999999999Z"
MAX_TIMESTAMP = DatetimeWithNanoseconds(
    9999, 12, 31, 23, 59, 59, nanosecond=999_999_999, tzinfo=dt.UTC
)


def _ts_key(value: dt.datetime) -> tuple[dt.datetime, int]:
    """Exact UTC timestamp ordering key preserving nanoseconds."""
    utc = value.astimezone(dt.UTC)
    nanosecond = getattr(value, "nanosecond", 0) or utc.microsecond * 1000
    return (utc.replace(microsecond=0), int(nanosecond))


def _read_indexes(
    database: Any,
) -> tuple[dict[int, list[tuple[int, dt.datetime, str]]], list[tuple[bool, dt.datetime | None, str]]]:
    """Read both indexes in one snapshot by key ranges."""
    per_shard: dict[int, list[tuple[int, dt.datetime, str]]] = {}
    with database.snapshot(multi_use=True) as snapshot:
        for shard in range(OPEN_SHARDS):
            rows = [
                (int(row_shard), row_expiry, str(rid))
                for row_shard, row_expiry, rid in snapshot.read(
                    table="tr_reservation",
                    columns=("open_shard", "open_expires_at", "reservation_id"),
                    keyset=KeySet(ranges=[KeyRange(start_closed=[shard], end_closed=[shard])]),
                    index=NEW_INDEX,
                )
            ]
            assert all(row_shard == shard for row_shard, _, _ in rows), rows
            order = [(_ts_key(exp), rid) for _, exp, rid in rows]
            assert order == sorted(order), (shard, rows)
            per_shard[shard] = rows
        # The whole index, by no shard: a settled row has no entry, and none under NULL either.
        whole = [
            (row_shard, str(rid))
            for row_shard, rid in snapshot.read(
                table="tr_reservation",
                columns=("open_shard", "reservation_id"),
                keyset=KeySet(all_=True),
                index=NEW_INDEX,
            )
        ]
        assert sorted(whole, key=str) == sorted(
            ((shard, rid) for rows in per_shard.values() for shard, _, rid in rows), key=str
        )

        old_rows = [
            (bool(settled), exp, str(rid))
            for settled, exp, rid in snapshot.read(
                table="tr_reservation",
                columns=("settled", "expires_at", "reservation_id"),
                keyset=KeySet(ranges=[KeyRange(start_closed=[False], end_closed=[False])]),
                index=OLD_INDEX,
            )
        ]
    assert all(settled is False for settled, _, _ in old_rows), old_rows
    return per_shard, old_rows


def _assert_indexes_match(
    per_shard: dict[int, list[tuple[int, dt.datetime, str]]],
    old_rows: list[tuple[bool, dt.datetime | None, str]],
    *,
    expected_open: dict[str, tuple[int, dt.datetime | None]],
    our_ids: set[str],
    empty_shard: int,
) -> None:
    all_new = [entry for shard in range(OPEN_SHARDS) for entry in per_shard[shard]]
    all_new_rids = [rid for _, _, rid in all_new]
    assert len(all_new_rids) == len(set(all_new_rids)), "duplicate reservation_id across shards"

    # Whole-snapshot parity between tr_reservation_open_by_expiry (merged over
    # all sixteen shards) and tr_reservation_by_expiry for settled = false,
    # with null-expiry rows first in the old index and, as the latest time there is, last in the new one.
    old_null = [rid for _, exp, rid in old_rows if exp is None]
    old_dated = [(exp, rid) for _, exp, rid in old_rows if exp is not None]
    assert [rid for _, _, rid in old_rows] == [*old_null, *(rid for _, rid in old_dated)]

    merged_new = sorted(
        ((exp, rid) for _, exp, rid in all_new),
        key=lambda item: (_ts_key(item[0]), item[1]),
    )
    expected_from_old = sorted(
        [*old_dated, *((MAX_TIMESTAMP, rid) for rid in old_null)],
        key=lambda item: (_ts_key(item[0]), item[1]),
    )
    assert [(_ts_key(exp), rid) for exp, rid in merged_new] == [
        (_ts_key(exp), rid) for exp, rid in expected_from_old
    ]

    # Exact assertions on this test's own rows, isolated from other tests in
    # the shared emulator database.
    our_new = [entry for entry in all_new if entry[2] in our_ids]
    our_by_rid = {rid: (shard, exp) for shard, exp, rid in our_new}
    assert set(our_by_rid) == set(expected_open)
    assert not any(rid in our_ids for _, _, rid in per_shard[empty_shard])

    for rid, (want_shard, want_expiry) in expected_open.items():
        got_shard, got_exp = our_by_rid[rid]
        assert got_shard == want_shard, (rid, got_shard, want_shard)
        if want_expiry is None:
            assert isinstance(got_exp, DatetimeWithNanoseconds)
            assert got_exp.rfc3339() == MAX_TIMESTAMP_RFC3339, (rid, got_exp.rfc3339())
        else:
            assert _ts_key(got_exp) == _ts_key(want_expiry), (rid, got_exp, want_expiry)

    # Each open row's own expiry is what was written: one without any, and one that has
    # the latest time there is, are two cases, though the new index has one time for both.
    held = {rid: exp for _, exp, rid in old_rows if rid in our_ids}
    assert {rid: None if exp is None else _ts_key(exp) for rid, exp in held.items()} == {
        rid: None if want is None else _ts_key(want) for rid, (_, want) in expected_open.items()
    }
    assert our_ids.intersection(old_null) and our_ids.intersection(rid for _, rid in old_dated)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_open_reservation_index_tracks_open_rows_across_all_shards(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    unique: str,
) -> None:
    database, _ = native_emulator_resources

    # Fixed historical timestamps with no dependence on real time.
    base = dt.datetime(2025, 1, 15, 10, 0, 0, tzinfo=dt.UTC)
    minute = dt.timedelta(minutes=1)
    us = dt.timedelta(microseconds=1)
    t_early = base + 5 * minute
    t_mid = base + 10 * minute
    t_late = base + 20 * minute
    t_settled_at = base + 30 * minute
    t_put_off = base + 45 * minute

    # Ask the emulator itself for each candidate ID's shard so placement across
    # all sixteen shards is exact without reimplementing FarmHash in Python.
    by_shard: dict[int, list[str]] = {shard: [] for shard in range(OPEN_SHARDS)}
    made = 0
    while any(len(ids) < 5 for ids in by_shard.values()):
        candidates = [f"res-open-{unique}-{i:05d}" for i in range(made, made + 400)]
        made += len(candidates)
        with database.snapshot() as snapshot:
            for rid, shard in snapshot.execute_sql(
                "SELECT id, MOD(MOD(FARM_FINGERPRINT(id), @n) + @n, @n) FROM UNNEST(@ids) AS id",
                params={"ids": candidates, "n": OPEN_SHARDS},
                param_types={
                    "ids": param_types.Array(param_types.STRING),
                    "n": param_types.INT64,
                },
            ):
                by_shard[int(shard)].append(str(rid))

    empty_shard = 1
    seeded: list[tuple[str, bool, dt.datetime | None, dt.datetime | None]] = []
    expected_open: dict[str, tuple[int, dt.datetime | None]] = {}

    def add(
        shard: int,
        *,
        settled: bool,
        expires_at: dt.datetime | None,
        terminal_at: dt.datetime | None = None,
    ) -> str:
        rid = by_shard[shard].pop(0)
        seeded.append((rid, settled, expires_at, terminal_at))
        if not settled:
            expected_open[rid] = (shard, expires_at)
        return rid

    # Open rows with expiries, including multiple rows in one shard, ties
    # across shards, and sub-second spacing.
    add(0, settled=False, expires_at=t_early)
    add(0, settled=False, expires_at=t_mid)
    add(0, settled=False, expires_at=t_late)
    add(2, settled=False, expires_at=t_early + us)
    add(2, settled=False, expires_at=t_mid)
    for shard in range(3, OPEN_SHARDS):
        add(shard, settled=False, expires_at=base + shard * minute)

    # Open rows without an expiry (must appear last in the new index, not first),
    # and one whose own is the latest time there is, which stands among them by its ID.
    add(0, settled=False, expires_at=None)
    add(5, settled=False, expires_at=None)
    add(5, settled=False, expires_at=MAX_TIMESTAMP)

    # Settled rows (with and without an expiry, including one in empty_shard).
    add(0, settled=True, expires_at=t_early, terminal_at=t_settled_at)
    add(empty_shard, settled=True, expires_at=t_mid, terminal_at=t_settled_at)
    add(3, settled=True, expires_at=None, terminal_at=t_settled_at)

    # One row that transitions from open to settled, and one whose expiry is pushed back.
    settle_shard = 4
    extend_shard = 6
    to_settle_id = add(settle_shard, settled=False, expires_at=t_mid)
    to_extend_id = add(extend_shard, settled=False, expires_at=t_early)

    inserted_ids = [rid for rid, _, _, _ in seeded]
    our_ids = set(inserted_ids)
    workspace_id = f"ws-open-idx-{unique}"

    def insert_rows(transaction: Any) -> None:
        # Omit open_shard and open_expires_at: Spanner computes them.
        transaction.insert(
            "tr_reservation",
            ("reservation_id", "workspace_id", "settled", "expires_at", "terminal_at"),
            [
                (rid, workspace_id, settled, expires_at, terminal_at)
                for rid, settled, expires_at, terminal_at in seeded
            ],
        )

    def transition_rows(transaction: Any) -> None:
        assert transaction.execute_update(
            "UPDATE tr_reservation SET settled = true, terminal_at = @term WHERE reservation_id = @rid",
            params={"rid": to_settle_id, "term": t_settled_at},
            param_types={"rid": param_types.STRING, "term": param_types.TIMESTAMP},
        ) == 1
        assert transaction.execute_update(
            "UPDATE tr_reservation SET expires_at = @later WHERE reservation_id = @rid",
            params={"rid": to_extend_id, "later": t_put_off},
            param_types={"rid": param_types.STRING, "later": param_types.TIMESTAMP},
        ) == 1

    def delete_rows(transaction: Any) -> None:
        transaction.delete("tr_reservation", KeySet(keys=[(rid,) for rid in inserted_ids]))

    database.run_in_transaction(insert_rows)
    try:
        per_shard, old_rows = _read_indexes(database)
        _assert_indexes_match(
            per_shard,
            old_rows,
            expected_open=expected_open,
            our_ids=our_ids,
            empty_shard=empty_shard,
        )
        # Bounded range check before transition: to_extend_id sits at t_early, not t_put_off.
        with database.snapshot(multi_use=True) as snapshot:
            at_early = [
                str(rid)
                for (rid,) in snapshot.read(
                    table="tr_reservation",
                    columns=("reservation_id",),
                    keyset=KeySet(
                        ranges=[
                            KeyRange(
                                start_closed=[extend_shard, t_early],
                                end_closed=[extend_shard, t_early],
                            )
                        ]
                    ),
                    index=NEW_INDEX,
                )
            ]
            at_later = [
                str(rid)
                for (rid,) in snapshot.read(
                    table="tr_reservation",
                    columns=("reservation_id",),
                    keyset=KeySet(
                        ranges=[
                            KeyRange(
                                start_closed=[extend_shard, t_put_off],
                                end_closed=[extend_shard, t_put_off],
                            )
                        ]
                    ),
                    index=NEW_INDEX,
                )
            ]
        assert to_extend_id in at_early
        assert to_extend_id not in at_later

        # Transition: settle to_settle_id and push back to_extend_id's expiry.
        database.run_in_transaction(transition_rows)
        del expected_open[to_settle_id]
        expected_open[to_extend_id] = (extend_shard, t_put_off)

        per_shard_after, old_rows_after = _read_indexes(database)
        _assert_indexes_match(
            per_shard_after,
            old_rows_after,
            expected_open=expected_open,
            our_ids=our_ids,
            empty_shard=empty_shard,
        )

        # Confirm the settled row's computed columns are NULL and range reads reflect both updates.
        with database.snapshot(multi_use=True) as snapshot:
            [(settled_shard, settled_open_exp)] = list(
                snapshot.execute_sql(
                    "SELECT open_shard, open_expires_at FROM tr_reservation WHERE reservation_id = @rid",
                    params={"rid": to_settle_id},
                    param_types={"rid": param_types.STRING},
                )
            )
            at_early_after = [
                str(rid)
                for (rid,) in snapshot.read(
                    table="tr_reservation",
                    columns=("reservation_id",),
                    keyset=KeySet(
                        ranges=[
                            KeyRange(
                                start_closed=[extend_shard, t_early],
                                end_closed=[extend_shard, t_early],
                            )
                        ]
                    ),
                    index=NEW_INDEX,
                )
            ]
            at_later_after = [
                str(rid)
                for (rid,) in snapshot.read(
                    table="tr_reservation",
                    columns=("reservation_id",),
                    keyset=KeySet(
                        ranges=[
                            KeyRange(
                                start_closed=[extend_shard, t_put_off],
                                end_closed=[extend_shard, t_put_off],
                            )
                        ]
                    ),
                    index=NEW_INDEX,
                )
            ]
            at_settled_after = [
                str(rid)
                for (rid,) in snapshot.read(
                    table="tr_reservation",
                    columns=("reservation_id",),
                    keyset=KeySet(
                        ranges=[
                            KeyRange(
                                start_closed=[settle_shard, t_mid],
                                end_closed=[settle_shard, t_mid],
                            )
                        ]
                    ),
                    index=NEW_INDEX,
                )
            ]
        assert settled_shard is None and settled_open_exp is None
        assert to_extend_id not in at_early_after
        assert to_extend_id in at_later_after
        assert to_settle_id not in at_settled_after
    finally:
        database.run_in_transaction(delete_rows)
