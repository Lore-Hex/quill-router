"""tr_settle_followup for tests: the rows as a batch of the auditor's leaves them,
a database that holds only them, and what must hold of the claims on either that
or a real one (test_settle_followup_drain, conformance/test_settle_followups_native).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from google.cloud.spanner_v1 import KeySet, param_types

from trusted_router import storage_gcp_settle_followups as followups
from trusted_router.storage_gcp_settle_followups import (
    Checked,
    Claim,
    Followup,
    SpannerSettleFollowups,
)

NOW = dt.datetime(2026, 12, 19, 23, 59, 50, tzinfo=dt.UTC)
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
TODAY = dt.datetime(2026, 12, 19, tzinfo=dt.UTC)
TOMORROW = TODAY + dt.timedelta(days=1)
LEASE = dt.timedelta(seconds=followups.CLAIM_SECONDS)
_KEY, _COLUMNS = followups._KEY, followups._COLUMNS
# What says whether there is work to do, and whose it is.
_WORK = ("due_at", "pending_since", "claim_id", "claimed_until", "refill_generation", "called_at")
_NONE = [None] * len(_WORK)
_NOTHING = dict.fromkeys(_COLUMNS) | {"alerted": False}
MONTH = TODAY.replace(day=1)
LATER = dt.timedelta(minutes=5)


class Rows:
    """The table alone, in memory: what SpannerSettleFollowups asks of a database."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, ...], dict[str, Any]] = {}

    @contextmanager
    def snapshot(self) -> Iterator[Rows]:
        yield self

    def run_in_transaction(self, func: Callable[[Any], Any], **_options: Any) -> Any:
        return func(self)

    def execute_sql(self, sql: str, *, params: dict[str, Any], param_types: dict[str, Any]) -> list[tuple[Any, ...]]:
        assert sql == followups._DUE_SQL and set(params) == set(param_types) == {"now", "limit"}
        now = params["now"]
        due = [row for row in self.rows.values() if row["due_at"] is not None and row["due_at"] <= now
               and (row["claimed_until"] is None or row["claimed_until"] <= now)]
        found = [(*(row[name] for name in (*_KEY, "due_at")), max(row["due_at"], row["claimed_until"] or row["due_at"]))
                 for row in due]
        return sorted(found, key=lambda row: (row[-1], *row[:len(_KEY)]))[:params["limit"]]

    def read(self, table: str, columns: tuple[str, ...], keyset: Any) -> list[tuple[Any, ...]]:
        assert table == "tr_settle_followup"
        keys = list(self.rows) if keyset.all_ else [tuple(key) for key in keyset.keys]
        return [tuple(self.rows[key][name] for name in columns) for key in keys if key in self.rows]

    def insert_or_update(self, table: str, columns: tuple[str, ...], values: list[list[Any]]) -> None:
        for row in (dict(zip(columns, each, strict=True)) for each in values):
            self.rows.setdefault(tuple(row[name] for name in _KEY), dict(_NOTHING)).update(row)

    def update(self, table: str, columns: tuple[str, ...], values: list[list[Any]]) -> None:
        assert all(tuple(dict(zip(columns, each, strict=True))[name] for name in _KEY) in self.rows for each in values)
        self.insert_or_update(table, columns, values)


class Table:
    """The table of a database, a clock, and the workers that claim from it."""

    def __init__(self, database: Any, workspace: str = "ws-1", key: str = "kh-1") -> None:
        self.database, self.now, self.workspace, self.key = database, NOW, workspace, key
        self.queue = self.worker()

    def worker(self) -> SpannerSettleFollowups:
        return SpannerSettleFollowups(self.database, param_types, clock=lambda: self.now)

    def rows(self) -> dict[tuple[Any, ...], dict[str, Any]]:
        with self.database.snapshot() as snapshot:
            found = [dict(zip(_COLUMNS, row, strict=True))
                     for row in snapshot.read("tr_settle_followup", _COLUMNS, KeySet(all_=True))]
        return {tuple(row[name] for name in _KEY): row for row in found if row["workspace_id"] == self.workspace}

    def row(self, window: str = "", start: dt.datetime = EPOCH) -> dict[str, Any] | None:
        return self.rows().get((self.workspace, self.key if window else "", window, start))

    def batch(
        self, *, windows: dict[tuple[str, dt.datetime], int] | None = None, workspace: bool = True,
        charged: bool = True, model: str = "a/x", provider: str = "a", called_at: dt.datetime | None = None,
    ) -> None:
        """What the auditor's commit does (fastpath/internal/store/followup.go,
        whose own tests hold it): it adds to the generation of what it finds,
        keeps a claim, a later settle's facts and a window instance's highest total,
        makes due at once what was not, and asks for nothing of an instance whose
        owner was told."""
        def txn(transaction: Any) -> None:
            asked: dict[tuple[Any, ...], dict[str, Any]] = {}
            if workspace:
                asked[self.workspace, "", "", EPOCH] = {
                    "model": model, "provider": provider, "called_at": called_at or self.now}
            for (window, start), total in (windows or {}).items():
                asked[self.workspace, self.key, window, start] = {"total": total}
            read = transaction.read("tr_settle_followup", _COLUMNS, KeySet(keys=[list(key) for key in asked]))
            found = {tuple(row[:4]): dict(zip(_COLUMNS, row, strict=True)) for row in read}
            values = []
            for key, says in asked.items():
                row = found.get(key) or {**_NOTHING, **dict(zip(_KEY, key, strict=True)), "generation": 0}
                if row["alerted"]:
                    continue
                if key[1]:
                    row["total"] = max(row["total"] or 0, says["total"])
                elif row["called_at"] is None or row["called_at"] <= says["called_at"]:
                    row.update(says)
                row["generation"] += 1
                row["pending_since"] = row["pending_since"] or self.now
                row["due_at"] = min(row["due_at"] or self.now, self.now)
                if charged and not key[1]:
                    row["refill_generation"] = row["generation"]
                values.append([row[name] for name in _COLUMNS])
            if values:
                transaction.insert_or_update("tr_settle_followup", _COLUMNS, values)

        self.database.run_in_transaction(txn)

    def holds(self, claim: Claim) -> list[bool]:
        """Whether each of its rows is still the claim's."""
        held = [self.queue.holds(replace(claim, rows=(row,))) for row in claim.rows]
        assert self.queue.holds(claim) is all(held)
        return held

    def claim(self, limit: int = 50) -> Claim | None:
        """All that is due, as one check's."""
        return self.queue.claim([row.key for row in self.queue.due(limit=limit)])

    def claimed(self, limit: int = 50) -> Claim:
        claim = self.claim(limit)
        assert claim is not None
        return claim


def _only(claim: Claim) -> Followup:
    (row,) = claim.rows
    return row


def _all(claim: Claim) -> list[Checked]:
    """Every check of it made."""
    return [Checked(row, refilled=True, recorded=True) for row in claim.rows]


def a_claim_takes_what_has_waited_longest(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    table.now += dt.timedelta(seconds=1)
    table.batch(model="b/y", provider="b")
    table.now += dt.timedelta(seconds=1)
    table.batch(windows={("weekly", TODAY): 9}, workspace=False)
    claim = table.claimed(limit=2)
    assert (claim.at, claim.until) == (table.now, table.now + LEASE)
    by_window = {row.window: row for row in claim.rows}
    later = NOW + dt.timedelta(seconds=1)
    assert by_window == {
        "daily": Followup(table.workspace, table.key, "daily", TODAY, 1, NOW, NOW, total=7),
        "": Followup(table.workspace, "", "", EPOCH, 1, later, later, refill_generation=1, model="b/y", provider="b",
                     called_at=later),
    }
    other = table.claimed(limit=2)
    assert _only(other).window == "weekly" and other.id != claim.id
    assert table.claim(limit=2) is None


def a_claim_holds_its_rows_until_it_runs_out(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7})
    first = table.claimed()
    table.now = first.until - dt.timedelta(microseconds=1)
    assert table.claim() is None and table.holds(first) == [True, True]
    table.now = first.until
    # Nobody else has them yet, so they are its own still.
    assert table.holds(first) == [True, True]
    second = table.claimed()
    assert set(second.rows) == set(first.rows) and second.id != first.id
    # The first worker's are another's now, whatever it found.
    before = table.rows()
    late = [Checked(row, "late", LATER) if row.window else Checked(row, refilled=True, recorded=True) for row in first.rows]
    for again in (False, True):
        assert table.holds(first) == [False, False]
        assert table.queue.finish(first, late) == ["lost", "lost"] and table.rows() == before
        if again:
            break
        assert table.holds(second) == [True, True]
        assert table.queue.finish(second, _all(second)) == ["finished", "finished"]
        # Nor once those are finished.
        before = table.rows()
    assert table.holds(second) == [False, False]


def what_a_claim_ran_out_on_goes_behind_the_rest(table: Table) -> None:
    """It has been due for longer, and is as late as it was."""
    table.batch()
    for _ in range(3):
        table.claimed(limit=1)
        table.batch(windows={("daily", TODAY): 7}, workspace=False)
        table.now += LEASE
        assert _only(table.claimed(limit=1)).window == "daily"
        assert [(row.key[1], row.due_at, row.since) for row in table.queue.due(limit=1)] == [("", NOW, table.now)]
        table.queue.told(table.workspace, table.key, [("daily", TODAY, 7)])
        row = table.row()
        assert row is not None and row["due_at"] == NOW
        table.key += "-"


def those_due_since_one_moment_have_one_order(table: Table) -> None:
    """Else one that looks for a few at a time could find the same few for ever."""
    key, windows = table.key, {("weekly", TODAY): 7, ("daily", TOMORROW): 7, ("daily", TODAY): 7}
    for last in ("b", "a"):
        table.key = key + last
        table.batch(windows=windows, workspace=last == "a")
    in_order = [("", "", EPOCH)] + [
        (key + last, *each) for last in ("a", "b") for each in (("daily", TODAY), ("daily", TOMORROW), ("weekly", TODAY))]
    for limit in range(1, len(in_order) + 1):
        assert [row.key[1:] for row in table.queue.due(limit=limit)] == in_order[:limit]


def a_finished_row_keeps_what_it_knows(table: Table) -> None:
    for generation in (1, 2):
        table.batch(windows={("daily", TODAY): 7 * generation})
        claim = table.claimed()
        assert {(row.window, row.generation, row.refill_generation, row.total) for row in claim.rows} == {
            ("", generation, generation, 0), ("daily", generation, None, 7 * generation)}
        assert table.queue.finish(claim, _all(claim)) == ["finished", "finished"]
        for row in table.rows().values():
            assert row["generation"] == generation and not row["alerted"]
            assert [row[name] for name in _WORK] == _NONE
        assert table.claim() is None


def a_window_that_was_told_of_is_checked_no_more(table: Table) -> None:
    for meanwhile in (False, True):
        day = TODAY + dt.timedelta(days=meanwhile)
        table.batch(windows={("daily", day): 7, ("weekly", TODAY): 7}, workspace=False)
        claim = table.claimed()
        if meanwhile:
            table.batch(windows={("daily", day): 9}, workspace=False)
        assert set(table.queue.finish(claim, [
            Checked(row, told=row.window == "daily") for row in claim.rows])) == {"finished"}
        row = table.row("daily", day)
        assert row is not None and row["alerted"] and [row[name] for name in _WORK] == _NONE
        table.batch(windows={("daily", day): 11}, workspace=False)
        assert table.claim() is None


def what_the_settle_path_told_of_is_checked_no_more(table: Table) -> None:
    """Of the instances it names alone: before a batch asks, before a worker looks,
    and while one has the row, which then sends nothing and ends nothing else."""
    def told(*windows: str) -> None:
        table.queue.told(table.workspace, table.key, [(window, TODAY, 9) for window in windows])

    told("daily")
    table.batch(windows={("daily", TODAY): 9, ("weekly", TODAY): 9, ("monthly", MONTH): 9}, workspace=False)
    row = table.row("daily", TODAY)
    assert row is not None and (row["total"], row["alerted"]) == (9, True) and [row[name] for name in _WORK] == _NONE
    told("weekly")
    row = table.row("weekly", TODAY)
    assert row is not None and (row["generation"], row["alerted"]) == (1, True)
    claim = table.claimed()
    assert _only(claim).window == "monthly" and table.holds(claim) == [True]
    table.queue.told(table.workspace, table.key, [("monthly", MONTH, 9)])
    assert table.holds(claim) == [False]
    assert table.queue.finish(claim, [Checked(_only(claim), "not sent", LATER)]) == ["finished"]
    table.batch(windows={("daily", TODAY): 10, ("weekly", TODAY): 10, ("monthly", MONTH): 10}, workspace=False)
    assert table.claim() is None and all(row["alerted"] for row in table.rows().values())
    assert {row["total"] for row in table.rows().values()} == {9}
    # Another instance's is. One email would tell of all that a claim has of a key,
    # so it waits if one of them was told of, whichever that is.
    for day, window in ((TOMORROW, "weekly"), (TOMORROW + dt.timedelta(days=1), "daily")):
        table.batch(windows={("daily", day): 9, ("weekly", day): 9}, workspace=False)
        claim = table.claimed()
        assert {row.window_start for row in claim.rows} == {day} and table.holds(claim) == [True, True]
        table.queue.told(table.workspace, table.key, [(window, day, 9)])
        assert sorted(table.holds(claim)) == [False, True]
        assert table.queue.finish(claim, _all(claim)) == ["finished"] * 2


def a_check_put_off_is_due_again_later(table: Table) -> None:
    table.batch()
    for _ in range(3):
        claim = table.claimed()
        assert table.queue.finish(claim, [Checked(_only(claim), "pending", LATER)]) == ["put_off"]
        row = table.row()
        assert row is not None and [row[name] for name in _WORK] == [table.now + LATER, NOW, None, None, 1, NOW]
        table.now += LATER - dt.timedelta(microseconds=1)
        assert table.claim() is None
        table.now += dt.timedelta(microseconds=1)
    # What the next batch asks for does not wait for it.
    claim = table.claimed()
    table.queue.finish(claim, [Checked(_only(claim), "pending", LATER)])
    table.batch()
    again = _only(table.claimed())
    assert (again.generation, again.refill_generation, again.pending_since) == (2, 2, NOW)


def the_half_of_a_check_that_was_made_is_not_put_off_with_the_other(table: Table) -> None:
    for half in ("refilled", "recorded"):
        table.batch()
        claim = table.claimed()
        asked = _only(claim)
        assert table.queue.finish(claim, [Checked(asked, "x", LATER, **{half: True})]) == ["put_off"]
        left = [None if half == "refilled" else asked.generation, None if half == "recorded" else table.now]
        row = table.row()
        assert row is not None and [row[name] for name in _WORK] == [table.now + LATER, table.now, None, None, *left]
        table.now += LATER
        claim = table.claimed()
        assert [_only(claim).refill_generation, _only(claim).called_at] == left
        assert table.queue.finish(claim, _all(claim)) == ["finished"]


def a_check_answers_for_no_settle_after_its_claim(table: Table) -> None:
    """Whichever halves it made, and whichever the later settle asks for."""
    for failed in ("", "x"):
        table.batch()
        claim = table.claimed()
        table.now += dt.timedelta(seconds=1)
        table.batch(charged=False)
        assert table.queue.finish(claim, [Checked(_only(claim), failed, LATER, refilled=True, recorded=True)]) == ["asked_again"]
        claim = table.claimed()
        assert (_only(claim).refill_generation, _only(claim).called_at) == (None, table.now)
        # One that charged, but was made before the latest.
        table.batch(called_at=table.now - LATER)
        assert table.queue.finish(claim, [Checked(_only(claim), failed, LATER, refilled=True, recorded=True)]) == ["asked_again"]
        claim = table.claimed()
        assert (_only(claim).refill_generation, _only(claim).called_at) == (_only(claim).generation, None)
        assert table.queue.finish(claim, _all(claim)) == ["finished"]


def a_batch_before_the_claim_is_checked_with_it(table: Table) -> None:
    """And a later one can have an earlier settle, or a counter turned back."""
    table.batch(windows={("daily", TODAY): 7}, model="a/x")
    table.now += dt.timedelta(seconds=3)
    table.batch(windows={("daily", TODAY): 8}, model="b/y", charged=False)
    table.batch(windows={("daily", TODAY): 6}, model="c/z", charged=False, called_at=NOW)
    claim = table.claimed()
    assert {row.window: (row.generation, row.refill_generation, row.model, row.total, row.pending_since)
            for row in claim.rows} == {"": (3, 1, "b/y", 0, NOW), "daily": (3, None, "", 8, NOW)}
    assert table.queue.finish(claim, _all(claim)) == ["finished", "finished"]


def a_batch_during_a_check_is_checked_after_it(table: Table) -> None:
    for made in (True, False):
        table.batch(windows={("daily", TODAY): 7})
        claim = table.claimed()
        assert table.queue.finish(claim, [Checked(row, "x") for row in claim.rows]) == ["put_off"] * 2
        claim = table.claimed()
        table.now += dt.timedelta(seconds=2)
        table.batch(windows={("daily", TODAY): 9})
        # Nobody else takes it meanwhile.
        assert table.claim() is None
        table.now += dt.timedelta(seconds=2)
        ends = _all(claim) if made else [Checked(row, "x", LATER) for row in claim.rows]
        assert table.queue.finish(claim, ends) == ["asked_again", "asked_again"]
        again = table.claimed()
        since = table.now if made else claim.rows[0].pending_since
        assert {(row.due_at, row.pending_since) for row in again.rows} == {(table.now, since)}
        assert {row.key: row.generation for row in again.rows} == {row.key: row.generation + 1 for row in claim.rows}
        assert {(row.total, row.refill_generation) for row in again.rows} == {(0, again.rows[0].generation), (9, None)}
        assert table.queue.finish(again, _all(again)) == ["finished", "finished"]


def a_batch_at_no_cost_asks_for_no_refill(table: Table) -> None:
    table.batch(charged=False)
    claim = table.claimed()
    assert _only(claim).refill_generation is None
    # Nor does it once the one before it is made, which is made once.
    for charged in (True, False):
        table.batch(charged=charged)
        assert table.queue.finish(claim, _all(claim)) == ["asked_again"]
        claim = table.claimed()
        assert (_only(claim).generation, _only(claim).refill_generation) == ((2, 2) if charged else (3, None))
    # One put off is still to be made, whatever comes meanwhile.
    table.batch()
    assert table.queue.finish(claim, _all(claim)) == ["asked_again"]
    claim = table.claimed()
    table.batch(charged=False)
    assert table.queue.finish(claim, [Checked(_only(claim), "pending", LATER)]) == ["asked_again"]
    again = table.claimed()
    assert (_only(again).generation, _only(again).refill_generation) == (5, 4)


def batches_on_both_sides_of_midnight_are_two_rows(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 1_200, ("monthly", TODAY.replace(day=1)): 1_200})
    table.now = TOMORROW + dt.timedelta(seconds=1)
    table.batch(windows={("daily", TOMORROW): 3, ("monthly", TODAY.replace(day=1)): 1_203})
    claim = table.claimed()
    assert {(row.window, row.window_start): row.total for row in claim.rows if row.window} == {
        ("daily", TODAY): 1_200, ("daily", TOMORROW): 3, ("monthly", TODAY.replace(day=1)): 1_203}


def a_check_of_a_window_that_is_no_clocks_ends_too(table: Table) -> None:
    """A counter's start is followed however far ahead it is, and forty days after
    this one there is no time."""
    end = dt.datetime(9999, 12, 1, tzinfo=dt.UTC)
    table.batch(windows={("daily", TODAY): 1, ("monthly", end): 1})
    claim = table.claimed()
    assert set(table.queue.finish(claim, _all(claim))) == {"finished"} and len(claim.rows) == 3
    row = table.row("monthly", end)
    assert row is not None and row["due_at"] is None


def two_that_look_at_once_do_not_both_claim(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7, ("weekly", TODAY): 7})
    late = table.worker()
    due = [row.key for row in late.due(limit=50)]
    won = table.claimed()
    before = table.rows()
    assert late.claim(due) is None and table.rows() == before and table.holds(won) == [True] * 3
    # One that was finished in between asks for nothing, and one that was put off waits
    # as long as that says.
    ends = [_all(won)[0], Checked(won.rows[1], "pending", LATER), Checked(won.rows[2], told=True)]
    assert table.queue.finish(won, ends) == ["finished", "put_off", "finished"]
    before = table.rows()
    assert late.claim(due) is None and table.rows() == before
    # What is still to be had of them is.
    table.batch()
    claim = late.claim(due)
    assert claim is not None and _only(claim).key == won.rows[0].key


def a_stalled_claim_ends_nothing_that_was_asked_for_since(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    stalled = table.claimed()
    late = ([Checked(_only(stalled))], [Checked(_only(stalled), "late", LATER)], [Checked(_only(stalled), told=True)])
    table.now = stalled.until
    other = table.claimed()
    table.queue.finish(other, _all(other))
    table.batch(windows={("daily", TODAY): 9}, workspace=False)
    for held in (False, True):
        claim = table.claimed() if held else None
        before = table.rows()
        for ends in late:
            assert table.queue.finish(stalled, ends) == ["lost"] and table.rows() == before
        if claim is not None:
            assert _only(claim).total == 9 and table.queue.finish(claim, _all(claim)) == ["finished"]


CASES = (
    a_claim_takes_what_has_waited_longest, a_claim_holds_its_rows_until_it_runs_out,
    what_a_claim_ran_out_on_goes_behind_the_rest, those_due_since_one_moment_have_one_order,
    a_finished_row_keeps_what_it_knows, a_window_that_was_told_of_is_checked_no_more,
    what_the_settle_path_told_of_is_checked_no_more, a_check_put_off_is_due_again_later,
    the_half_of_a_check_that_was_made_is_not_put_off_with_the_other, a_check_answers_for_no_settle_after_its_claim,
    a_batch_before_the_claim_is_checked_with_it, a_batch_during_a_check_is_checked_after_it,
    a_batch_at_no_cost_asks_for_no_refill, batches_on_both_sides_of_midnight_are_two_rows, a_check_of_a_window_that_is_no_clocks_ends_too, two_that_look_at_once_do_not_both_claim,
    a_stalled_claim_ends_nothing_that_was_asked_for_since,
)
