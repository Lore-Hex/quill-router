"""tr_settle_followup for tests: the rows as a batch of the auditor's leaves them,
a database that holds only them, and what must hold of the claims on either that
or a real one (test_settle_followup_drain, conformance/test_settle_followups_native).
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from google.cloud.spanner_v1 import KeySet, param_types

from trusted_router import storage_gcp_settle_followups as followups
from trusted_router.spend_windows import window_floors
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
# How long a row asked for again waits before it may be claimed again.
PAUSE = dt.timedelta(seconds=followups.ASKED_AGAIN_SECONDS)
_KEY, _COLUMNS = followups._KEY, followups._COLUMNS
# What says whether there is work to do, and whose it is.
_WORK = ("due_at", "pending_since", "claim_id", "claimed_until", "refill_generation", "called_at")
_NONE = [None] * len(_WORK)
_NOTHING = dict.fromkeys(_COLUMNS) | {"alerted": False}
MONTH = TODAY.replace(day=1)
LATER = dt.timedelta(minutes=5)
_BURST_FIXTURE = (
    Path(__file__).resolve().parents[1] / "fastpath" / "testdata" / "burst_settle_followups_v1.json"
)


def load_burst_fixture() -> dict[str, Any]:
    """Load the follow-up rows written by Go's burst store test."""
    data: dict[str, Any] = json.loads(_BURST_FIXTURE.read_text())
    return data


def parse_fixture_timestamp(value: str | None) -> dt.datetime | None:
    if value is None:
        return None
    return dt.datetime.fromisoformat(value)


def apply_burst_fixture_rows(
    table: Table,
    rows: list[dict[str, Any]],
    *,
    fixture_workspace: str,
    fixture_key: str,
) -> None:
    """Write one burst's fixture rows into table, rebinding workspace and key."""
    values = []
    for raw in rows:
        assert set(raw) == set(_COLUMNS)
        assert raw["workspace_id"] == fixture_workspace
        assert raw["key_hash"] in {"", fixture_key}
        mapped: dict[str, Any] = {
            "workspace_id": table.workspace,
            "key_hash": table.key if raw["key_hash"] else "",
            "spend_window": raw["spend_window"],
            "window_start": parse_fixture_timestamp(raw["window_start"]),
            "generation": raw["generation"],
            "due_at": parse_fixture_timestamp(raw["due_at"]),
            "pending_since": parse_fixture_timestamp(raw["pending_since"]),
            "claim_id": raw["claim_id"],
            "claimed_until": parse_fixture_timestamp(raw["claimed_until"]),
            "refill_generation": raw["refill_generation"],
            "model": raw["model"],
            "provider": raw["provider"],
            "called_at": parse_fixture_timestamp(raw["called_at"]),
            "total": raw["total"],
            "alerted": raw["alerted"],
        }
        values.append([mapped[name] for name in _COLUMNS])

    def txn(transaction: Any) -> None:
        transaction.insert_or_update("tr_settle_followup", _COLUMNS, values)

    table.database.run_in_transaction(txn)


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
        if sql == followups._LOCKED_SQL:
            assert tuple(params) == tuple(param_types) == _KEY
            return self.read("tr_settle_followup", _COLUMNS, KeySet(keys=[list(params.values())]))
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
        """One that waits no turn: the turns have tests of their own."""
        return SpannerSettleFollowups(self.database, param_types, clock=lambda: self.now, turn_seconds=0)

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

    def claims(self, limit: int = 50) -> dict[str, Claim]:
        """All that is due, by its window, of which each has one instance that is."""
        claims = [claim for row in self.queue.due(limit=limit) if (claim := self.queue.claim(row.key)) is not None]
        by_window = {claim.row.window: claim for claim in claims}
        assert len(by_window) == len(claims) and len({claim.id for claim in claims}) == len(claims)
        return by_window

    def claimed(self, limit: int = 50) -> Claim:
        """The one row that is due."""
        (claim,) = self.claims(limit).values()
        return claim


MADE = Checked(refilled=True, recorded=True)


def a_claim_takes_what_has_waited_longest(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    table.now += dt.timedelta(seconds=1)
    table.batch(model="b/y", provider="b")
    table.now += dt.timedelta(seconds=1)
    table.batch(windows={("weekly", TODAY): 9}, workspace=False)
    claims = table.claims(limit=2)
    assert {(claim.at, claim.until) for claim in claims.values()} == {(table.now, table.now + LEASE)}
    later = NOW + dt.timedelta(seconds=1)
    assert {window: claim.row for window, claim in claims.items()} == {
        "daily": Followup(table.workspace, table.key, "daily", TODAY, 1, NOW, NOW, total=7),
        "": Followup(table.workspace, "", "", EPOCH, 1, later, later, refill_generation=1, model="b/y", provider="b",
                     called_at=later),
    }
    assert table.claimed(limit=2).row.window == "weekly"
    assert not table.claims(limit=2)


def a_claim_holds_its_row_until_it_runs_out(table: Table) -> None:
    for windows, late in (({}, MADE), ({("daily", TODAY): 7}, Checked("late", LATER))):
        table.batch(windows=windows, workspace=not windows)
        first = table.claimed()
        table.now = first.until - dt.timedelta(microseconds=1)
        assert not table.claims() and table.queue.holds(first)
        table.now = first.until
        # Nobody else has it yet, so it is its own still.
        assert table.queue.holds(first)
        second = table.claimed()
        assert second.row == first.row and second.id != first.id
        # The first worker's is another's now, whatever it found.
        before = table.rows()
        assert not table.queue.holds(first)
        assert table.queue.finish(first, late) == "lost" and table.rows() == before
        assert table.queue.holds(second) and table.queue.finish(second, MADE) == "finished"
        # Nor is it once that one's check is ended.
        before = table.rows()
        assert not table.queue.holds(first) and not table.queue.holds(second)
        assert table.queue.finish(first, late) == "lost" and table.rows() == before


def a_claim_has_no_other_row_of_its_key(table: Table) -> None:
    """So what becomes of the one is nothing to the other."""
    table.batch(windows={("daily", TODAY): 7, ("weekly", TODAY): 7})
    claims, before = table.claims(), table.rows()
    assert table.queue.finish(claims["daily"], Checked("x", LATER)) == "put_off"
    assert {key[2] for key, row in table.rows().items() if row != before[key]} == {"daily"}
    assert [table.queue.holds(claims[window]) for window in ("", "daily", "weekly")] == [True, False, True]


def what_a_claim_ran_out_on_goes_behind_the_rest(table: Table) -> None:
    """It has been due for longer, and is as late as it was."""
    table.batch()
    for _ in range(3):
        table.claimed(limit=1)
        table.batch(windows={("daily", TODAY): 7}, workspace=False)
        table.now += LEASE
        assert table.claimed(limit=1).row.window == "daily"
        assert [(row.key[1], row.due_at) for row in table.queue.due(limit=1)] == [("", NOW)]
        table.queue.told(table.workspace, table.key, [("daily", TODAY, 7)])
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
        claims = table.claims()
        assert {(row.window, row.generation, row.refill_generation, row.total)
                for row in (claim.row for claim in claims.values())} == {
            ("", generation, generation, 0), ("daily", generation, None, 7 * generation)}
        assert [table.queue.finish(claim, MADE) for claim in claims.values()] == ["finished", "finished"]
        for row in table.rows().values():
            assert row["generation"] == generation and not row["alerted"]
            assert [row[name] for name in _WORK] == _NONE
        assert not table.claims()


def a_window_that_was_told_of_is_checked_no_more(table: Table) -> None:
    for meanwhile in (False, True):
        day = TODAY + dt.timedelta(days=meanwhile)
        table.batch(windows={("daily", day): 7, ("weekly", TODAY): 7}, workspace=False)
        claims = table.claims()
        if meanwhile:
            table.batch(windows={("daily", day): 9}, workspace=False)
        assert table.queue.finish(claims["daily"], Checked(told=True)) == "finished"
        assert table.queue.finish(claims["weekly"], Checked()) == "finished"
        row = table.row("daily", day)
        assert row is not None and row["alerted"] and [row[name] for name in _WORK] == _NONE
        table.batch(windows={("daily", day): 11}, workspace=False)
        assert not table.claims()


def what_the_settle_path_told_of_is_checked_no_more(table: Table) -> None:
    """Of the instances it names alone: before a batch asks, before a worker looks,
    and while one has the row, which then sends nothing."""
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
    assert claim.row.window == "monthly" and table.queue.holds(claim)
    table.queue.told(table.workspace, table.key, [("monthly", MONTH, 9)])
    assert not table.queue.holds(claim) and table.queue.finish(claim, Checked("not sent", LATER)) == "finished"
    table.batch(windows={("daily", TODAY): 10, ("weekly", TODAY): 10, ("monthly", MONTH): 10}, workspace=False)
    assert not table.claims() and all(row["alerted"] for row in table.rows().values())
    assert {row["total"] for row in table.rows().values()} == {9}
    # Another instance's is, and of two that a worker has, the one that was not told of.
    table.batch(windows={("daily", TOMORROW): 9, ("weekly", TOMORROW): 9}, workspace=False)
    claims = table.claims()
    table.queue.told(table.workspace, table.key, [("weekly", TOMORROW, 9)])
    assert {window: table.queue.holds(claim) for window, claim in claims.items()} == {"daily": True, "weekly": False}
    assert table.queue.finish(claims["daily"], Checked("not sent", LATER)) == "put_off"
    assert table.queue.finish(claims["weekly"], Checked("not sent", LATER)) == "finished"


def a_check_put_off_is_due_again_later(table: Table) -> None:
    table.batch()
    for _ in range(3):
        assert table.queue.finish(table.claimed(), Checked("pending", LATER)) == "put_off"
        row = table.row()
        assert row is not None and [row[name] for name in _WORK] == [table.now + LATER, NOW, None, None, 1, NOW]
        table.now += LATER - dt.timedelta(microseconds=1)
        assert not table.claims()
        table.now += dt.timedelta(microseconds=1)
    # What the next batch asks for does not wait for it.
    table.queue.finish(table.claimed(), Checked("pending", LATER))
    table.batch()
    again = table.claimed().row
    assert (again.generation, again.refill_generation, again.pending_since) == (2, 2, NOW)


def the_half_of_a_check_that_was_made_is_not_put_off_with_the_other(table: Table) -> None:
    for half in ("refilled", "recorded"):
        table.batch()
        claim = table.claimed()
        assert table.queue.finish(claim, Checked("x", LATER, **{half: True})) == "put_off"
        left = [None if half == "refilled" else claim.row.generation, None if half == "recorded" else table.now]
        row = table.row()
        assert row is not None and [row[name] for name in _WORK] == [table.now + LATER, table.now, None, None, *left]
        table.now += LATER
        claim = table.claimed()
        assert [claim.row.refill_generation, claim.row.called_at] == left
        assert table.queue.finish(claim, MADE) == "finished"


def a_check_answers_for_no_settle_after_its_claim(table: Table) -> None:
    """Whichever halves it made, and whichever the later settle asks for."""
    for failed in ("", "x"):
        made = Checked(failed, LATER, refilled=True, recorded=True)
        table.batch()
        claim = table.claimed()
        table.now += dt.timedelta(seconds=1)
        table.batch(charged=False)
        at = table.now
        assert table.queue.finish(claim, made) == "asked_again"
        table.now += PAUSE
        claim = table.claimed()
        assert (claim.row.refill_generation, claim.row.called_at) == (None, at)
        # One that charged, but was made before the latest.
        table.batch(called_at=table.now - LATER)
        assert table.queue.finish(claim, made) == "asked_again"
        table.now += PAUSE
        claim = table.claimed()
        assert (claim.row.refill_generation, claim.row.called_at) == (claim.row.generation, None)
        assert table.queue.finish(claim, MADE) == "finished"


def a_batch_before_the_claim_is_checked_with_it(table: Table) -> None:
    """And a later one can have an earlier settle, or a counter turned back."""
    table.batch(windows={("daily", TODAY): 7}, model="a/x")
    table.now += dt.timedelta(seconds=3)
    table.batch(windows={("daily", TODAY): 8}, model="b/y", charged=False)
    table.batch(windows={("daily", TODAY): 6}, model="c/z", charged=False, called_at=NOW)
    claims = table.claims()
    assert {window: (row.generation, row.refill_generation, row.model, row.total, row.pending_since)
            for window, row in ((window, claim.row) for window, claim in claims.items())} == {
        "": (3, 1, "b/y", 0, NOW), "daily": (3, None, "", 8, NOW)}
    assert {table.queue.finish(claim, MADE) for claim in claims.values()} == {"finished"}


def a_batch_during_a_check_is_checked_after_it(table: Table) -> None:
    for made in (True, False):
        table.batch(windows={("daily", TODAY): 7})
        assert {table.queue.finish(claim, Checked("x")) for claim in table.claims().values()} == {"put_off"}
        claims = table.claims()
        table.now += dt.timedelta(seconds=2)
        table.batch(windows={("daily", TODAY): 9})
        # Nobody else takes them meanwhile.
        assert not table.claims()
        table.now += dt.timedelta(seconds=2)
        end = MADE if made else Checked("x", LATER)
        at = table.now
        assert {table.queue.finish(claim, end) for claim in claims.values()} == {"asked_again"}
        table.now += PAUSE
        again = {window: claim.row for window, claim in table.claims().items()}
        for window, claim in claims.items():
            since = at if made else claim.row.pending_since
            assert (again[window].due_at, again[window].pending_since) == (at, since)
            assert again[window].generation == claim.row.generation + 1
        assert [(again[window].total, again[window].refill_generation) for window in ("", "daily")] == [
            (0, again[""].generation), (9, None)]
        table.now += LEASE
        assert {table.queue.finish(claim, MADE) for claim in table.claims().values()} == {"finished"}


def a_row_asked_again_waits_before_it_is_claimed_again(table: Table) -> None:
    """So that a busy workspace's row is not claimed on each look of each worker: the
    batches that ask for it meanwhile do not end the wait, and the next check takes
    what they all asked."""
    table.batch()
    claim = table.claimed()
    table.batch()
    assert table.queue.finish(claim, MADE) == "asked_again"
    row = table.row()
    assert row is not None and (row["claim_id"], row["claimed_until"], row["due_at"]) == (
        None, table.now + PAUSE, table.now)
    end = table.now + PAUSE
    table.now = end - dt.timedelta(microseconds=1)
    table.batch()
    assert not table.claims()
    table.now = end
    claim = table.claimed()
    assert (claim.row.generation, claim.row.due_at, claim.row.pending_since) == (3, end - PAUSE, end - PAUSE)
    assert table.queue.finish(claim, MADE) == "finished"


def a_batch_at_no_cost_asks_for_no_refill(table: Table) -> None:
    table.batch(charged=False)
    claim = table.claimed()
    assert claim.row.refill_generation is None
    # Nor does it once the one before it is made, which is made once.
    for charged in (True, False):
        table.batch(charged=charged)
        assert table.queue.finish(claim, MADE) == "asked_again"
        table.now += PAUSE
        claim = table.claimed()
        assert (claim.row.generation, claim.row.refill_generation) == ((2, 2) if charged else (3, None))
    # One put off is still to be made, whatever comes meanwhile.
    table.batch()
    assert table.queue.finish(claim, MADE) == "asked_again"
    table.now += PAUSE
    claim = table.claimed()
    table.batch(charged=False)
    assert table.queue.finish(claim, Checked("pending", LATER)) == "asked_again"
    table.now += PAUSE
    again = table.claimed().row
    assert (again.generation, again.refill_generation) == (5, 4)


def batches_on_both_sides_of_midnight_are_two_rows(table: Table) -> None:
    """Nor do two on both sides of a week's or a month's turn share one; what does not
    turn with them is one."""
    key = table.key
    for n, turn in enumerate((dt.datetime(2026, 12, 20, tzinfo=dt.UTC), dt.datetime(2026, 12, 21, tzinfo=dt.UTC),
                              dt.datetime(2027, 1, 1, tzinfo=dt.UTC))):
        table.key, table.now = f"{key}-{n}", turn - dt.timedelta(seconds=1)
        ended, began = window_floors(table.now), window_floors(turn)
        assert sum(ended[window] != began[window] for window in began) == (1, 2, 2)[n]
        table.batch(windows={each: 1_200 for each in ended.items()}, workspace=False)
        table.now = turn + dt.timedelta(seconds=1)
        table.batch(windows={each: 1_203 if each in ended.items() else 3 for each in began.items()}, workspace=False)
        claims = [claim for row in table.queue.due(limit=50) if (claim := table.queue.claim(row.key))]
        assert {(claim.row.window, claim.row.window_start): claim.row.total for claim in claims} == {
            **{each: 1_200 for each in ended.items()},
            **{each: 1_203 if each in ended.items() else 3 for each in began.items()}}
        assert {table.queue.finish(claim, MADE) for claim in claims} == {"finished"}
    table.key = key


def a_check_of_a_window_that_is_no_clocks_ends_too(table: Table) -> None:
    """A counter's start is followed however far ahead it is, and forty days after
    this one there is no time."""
    end = dt.datetime(9999, 12, 1, tzinfo=dt.UTC)
    table.batch(windows={("monthly", end): 1}, workspace=False)
    assert table.queue.finish(table.claimed(), Checked()) == "finished"
    row = table.row("monthly", end)
    assert row is not None and row["due_at"] is None


def two_that_look_at_once_do_not_both_claim(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7, ("weekly", TODAY): 7})
    late = table.worker()
    due = [row.key for row in late.due(limit=50)]
    won, before = table.claims(), table.rows()
    assert len(won) == 3 and [late.claim(key) for key in due] == [None] * 3 and table.rows() == before
    assert all(table.queue.holds(claim) for claim in won.values())
    # One that was finished in between asks for nothing, and one that was put off waits
    # as long as that says.
    ends = {"": MADE, "daily": Checked("pending", LATER), "weekly": Checked(told=True)}
    assert [table.queue.finish(won[window], end) for window, end in ends.items()] == ["finished", "put_off", "finished"]
    before = table.rows()
    assert [late.claim(key) for key in due] == [None] * 3 and table.rows() == before
    # One that is asked for again is to be had.
    table.batch()
    assert [claim.row.key for key in due if (claim := late.claim(key))] == [won[""].row.key]


def a_row_that_is_gone_is_nobodys(table: Table) -> None:
    table.batch()
    claim = table.claimed()
    gone = replace(claim, row=replace(claim.row, key_hash="kh-gone"))
    assert table.queue.claim(gone.row.key) is None and not table.queue.holds(gone)
    assert table.queue.finish(gone, MADE) == "lost" and len(table.rows()) == 1


def a_stalled_claim_ends_nothing_that_was_asked_for_since(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    stalled = table.claimed()
    table.now = stalled.until
    table.queue.finish(table.claimed(), Checked())
    table.batch(windows={("daily", TODAY): 9}, workspace=False)
    for held in (False, True):
        claim = table.claimed() if held else None
        before = table.rows()
        for late in (Checked(), Checked("late", LATER), Checked(told=True)):
            assert table.queue.finish(stalled, late) == "lost" and table.rows() == before
        if claim is not None:
            assert claim.row.total == 9 and table.queue.finish(claim, Checked()) == "finished"


def burst_followups_across_turned_days_drain_cleanly(table: Table) -> None:
    """Rows produced by Go's burst writer for two bursts of one key across a day
    and ISO-week turn drain cleanly on each burst, leave nothing pending, and
    check each workspace and window row the exact number of times expected."""
    fixture = load_burst_fixture()
    bursts = fixture["bursts"]
    assert len(bursts) == 2
    fixture_ws, fixture_key = fixture["workspace_id"], fixture["key_hash"]

    day1_at = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)
    day2_at = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.UTC)
    day1_floor = dt.datetime(2026, 11, 29, tzinfo=dt.UTC)
    week1_floor = dt.datetime(2026, 11, 23, tzinfo=dt.UTC)
    month1_floor = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
    day2_floor = dt.datetime(2026, 11, 30, tzinfo=dt.UTC)
    week2_floor = dt.datetime(2026, 11, 30, tzinfo=dt.UTC)

    expected_bursts = [
        (
            day1_at,
            4,
            {
                ("", EPOCH): Followup(
                    table.workspace, "", "", EPOCH, 2, day1_at, day1_at,
                    refill_generation=2, model="fixture-lab/model-v1", provider="fixture-provider",
                    called_at=dt.datetime(2026, 11, 29, 12, 0, 3, tzinfo=dt.UTC), total=0,
                ),
                ("daily", day1_floor): Followup(
                    table.workspace, table.key, "daily", day1_floor, 2, day1_at, day1_at, total=1500,
                ),
                ("weekly", week1_floor): Followup(
                    table.workspace, table.key, "weekly", week1_floor, 2, day1_at, day1_at, total=1500,
                ),
                ("monthly", month1_floor): Followup(
                    table.workspace, table.key, "monthly", month1_floor, 2, day1_at, day1_at, total=1500,
                ),
            },
        ),
        (
            day2_at,
            6,
            {
                ("", EPOCH): Followup(
                    table.workspace, "", "", EPOCH, 4, day2_at, day2_at,
                    refill_generation=4, model="fixture-lab/model-v1", provider="fixture-provider",
                    called_at=dt.datetime(2026, 11, 30, 12, 0, 3, tzinfo=dt.UTC), total=0,
                ),
                ("daily", day2_floor): Followup(
                    table.workspace, table.key, "daily", day2_floor, 2, day2_at, day2_at, total=1700,
                ),
                ("weekly", week2_floor): Followup(
                    table.workspace, table.key, "weekly", week2_floor, 2, day2_at, day2_at, total=1700,
                ),
                ("monthly", month1_floor): Followup(
                    table.workspace, table.key, "monthly", month1_floor, 4, day2_at, day2_at, total=3200,
                ),
            },
        ),
    ]

    checked_counts: Counter[tuple[str, dt.datetime]] = Counter()
    for burst, (expected_at, expected_total_rows, expected_claimed) in zip(bursts, expected_bursts, strict=True):
        burst_at = parse_fixture_timestamp(burst["at"])
        assert burst_at == expected_at
        table.now = burst_at
        apply_burst_fixture_rows(table, burst["rows"], fixture_workspace=fixture_ws, fixture_key=fixture_key)

        claimed_this_burst: dict[tuple[str, dt.datetime], Followup] = {}
        while due := table.queue.due(limit=50):
            for item in due:
                claim = table.queue.claim(item.key)
                assert claim is not None
                assert table.queue.holds(claim)
                pair = (claim.row.window, claim.row.window_start)
                assert pair not in claimed_this_burst
                claimed_this_burst[pair] = claim.row
                checked_counts[pair] += 1
                end = MADE if not claim.row.key_hash else Checked()
                assert table.queue.finish(claim, end) == "finished"
                assert not table.queue.holds(claim)

        assert claimed_this_burst == expected_claimed
        assert not table.queue.due(limit=50)
        persisted = table.rows()
        assert len(persisted) == expected_total_rows
        for row in persisted.values():
            assert [row[name] for name in _WORK] == _NONE and not row["alerted"]

    assert dict(checked_counts) == {
        ("", EPOCH): 2,
        ("daily", day1_floor): 1,
        ("daily", day2_floor): 1,
        ("weekly", week1_floor): 1,
        ("weekly", week2_floor): 1,
        ("monthly", month1_floor): 2,
    }


class _CountingDatabase:
    """Wrap a database (Rows or Spanner Database) to count strong single-use
    snapshots and read-write transactions."""

    def __init__(
        self,
        inner: Any,
        *,
        before_transaction: Callable[[], None] | None = None,
        snapshot_fails: Exception | None = None,
    ) -> None:
        self._inner = inner
        self._before_transaction = before_transaction
        self._snapshot_fails = snapshot_fails
        self.snapshots = 0
        self.snapshot_options: list[dict[str, Any]] = []
        self.transactions = 0

    def snapshot(self, *args: Any, **kwargs: Any) -> Any:
        self.snapshots += 1
        self.snapshot_options.append(dict(kwargs))
        if self._snapshot_fails is not None:
            raise self._snapshot_fails
        return self._inner.snapshot(*args, **kwargs)

    def run_in_transaction(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self._before_transaction is not None:
            self._before_transaction()
        self.transactions += 1
        return self._inner.run_in_transaction(func, *args, **kwargs)


def _is_strong_single_use(options: dict[str, Any]) -> bool:
    return not options.get("multi_use") and all(
        options.get(name) is None
        for name in ("read_timestamp", "min_read_timestamp", "max_staleness", "exact_staleness")
    )


def a_row_claimed_by_another_worker_is_refused_without_a_transaction(table: Table) -> None:
    """A worker whose due list is behind another's claim sees claimed_until > now in
    its snapshot read and returns None without starting a read-write transaction or
    recording a refusal."""
    table.batch(windows={("daily", TODAY): 7})
    won = table.claims()
    assert set(won) == {"", "daily"}
    before = table.rows()
    counting = _CountingDatabase(table.database)
    late = SpannerSettleFollowups(counting, param_types, clock=lambda: table.now)
    # Just after the claim, and one microsecond before it runs out.
    for at in (NOW, NOW + LEASE - dt.timedelta(microseconds=1)):
        table.now = at
        for claim in won.values():
            assert late.claim(claim.row.key) is None
    assert counting.transactions == 0
    assert counting.snapshots == 4
    assert all(_is_strong_single_use(opts) for opts in counting.snapshot_options)
    assert not late._refused
    assert late.passed_over == {"read": 4}
    assert table.rows() == before
    assert all(table.queue.holds(claim) for claim in won.values())


def a_free_due_row_is_claimed_with_one_transaction(table: Table) -> None:
    """A free, due row (never claimed, or with an expired claim) passes the snapshot
    check and is claimed in one read-write transaction."""
    table.batch(model="b/y", provider="b")
    key = (table.workspace, "", "", EPOCH)
    counting = _CountingDatabase(table.database)
    worker = SpannerSettleFollowups(counting, param_types, clock=lambda: table.now)
    first = worker.claim(key)
    assert first is not None
    assert (first.at, first.until) == (NOW, NOW + LEASE)
    assert first.row == Followup(
        table.workspace, "", "", EPOCH, 1, NOW, NOW,
        refill_generation=1, model="b/y", provider="b", called_at=NOW,
    )
    assert counting.snapshots == 1 and counting.transactions == 1
    assert all(_is_strong_single_use(opts) for opts in counting.snapshot_options)
    assert not worker._refused and not worker.passed_over
    assert table.queue.holds(first)

    # Once the claim runs out (claimed_until == now), another worker claims it in one transaction.
    table.now = first.until
    counting_next = _CountingDatabase(table.database)
    next_worker = SpannerSettleFollowups(counting_next, param_types, clock=lambda: table.now)
    second = next_worker.claim(key)
    assert second is not None and second.id != first.id and second.row == first.row
    assert counting_next.snapshots == 1 and counting_next.transactions == 1
    assert all(_is_strong_single_use(opts) for opts in counting_next.snapshot_options)
    assert not next_worker._refused
    assert table.queue.holds(second) and not table.queue.holds(first)


def a_row_asked_for_again_since_a_look_is_not_claimed_from_that_look(table: Table) -> None:
    """Every worker that has yet to come to it would claim it at once otherwise,
    whenever its turn is."""
    table.batch()

    def checked_and_asked_again() -> None:
        assert table.queue.finish(table.claimed(), MADE) == "finished"
        table.batch()

    # Found by the read before the transaction, and only in it.
    for of, before_transaction in (("read", None), ("transaction", checked_and_asked_again)):
        table.now += dt.timedelta(seconds=1)
        late = SpannerSettleFollowups(
            _CountingDatabase(table.database, before_transaction=before_transaction), param_types,
            clock=lambda: table.now, turn_seconds=0)
        (seen,) = late.due(limit=50)
        if of == "read":
            checked_and_asked_again()
        before = table.rows() if of == "read" else None
        assert late.claim(seen.key, seen.since) is None
        assert late.passed_over == {of: 1} and not late._refused and before in (None, table.rows())
    # As it is found now it can be claimed, and so it can once that claim ran out.
    for since in (table.now, table.now + LEASE):
        table.now = since
        (seen,) = table.queue.due(limit=50)
        assert seen.since == since and table.queue.claim(seen.key, seen.since) is not None


def a_row_claimed_between_snapshot_and_transaction_is_refused(table: Table) -> None:
    """When the snapshot read finds a row free but another worker claims it before this
    worker's transaction runs, the transaction still refuses it and leaves the first
    worker's claim standing."""
    table.batch()
    key = (table.workspace, "", "", EPOCH)
    first: list[Claim] = []

    def other_worker_claims() -> None:
        assert counting.snapshots == 1
        if not first:
            won = table.queue.claim(key)
            assert won is not None
            first.append(won)

    counting = _CountingDatabase(table.database, before_transaction=other_worker_claims)
    late = SpannerSettleFollowups(counting, param_types, clock=lambda: table.now)
    assert late.claim(key) is None
    assert len(first) == 1
    assert counting.snapshots == 1 and counting.transactions == 1
    assert all(_is_strong_single_use(opts) for opts in counting.snapshot_options)
    assert not late._refused
    assert late.passed_over == {"transaction": 1}
    assert table.queue.holds(first[0])
    row = table.row()
    assert row is not None and row["claim_id"] == first[0].id and row["claimed_until"] == first[0].until


def a_row_not_yet_due_or_missing_is_refused_without_a_transaction(table: Table) -> None:
    """A missing row, a row not yet due (due_at > now), and a finished row (due_at null)
    are all refused by the snapshot read with no read-write transaction."""
    counting = _CountingDatabase(table.database)
    worker = SpannerSettleFollowups(counting, param_types, clock=lambda: table.now)

    # No row in the table.
    missing = (table.workspace, "kh-missing", "daily", TODAY)
    assert worker.claim(missing) is None
    assert counting.snapshots == 1 and counting.transactions == 0

    # A row put off until NOW + LATER is not yet due one microsecond before then.
    table.batch()
    put_off_claim = table.claimed()
    assert table.queue.finish(put_off_claim, Checked("pending", LATER)) == "put_off"
    table.now = NOW + LATER - dt.timedelta(microseconds=1)
    assert worker.claim(put_off_claim.row.key) is None
    assert counting.snapshots == 2 and counting.transactions == 0

    # A finished row has due_at = NULL.
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    finished_claim = table.claimed()
    assert finished_claim.row.window == "daily"
    assert table.queue.finish(finished_claim, Checked()) == "finished"
    assert worker.claim(finished_claim.row.key) is None
    assert counting.snapshots == 3 and counting.transactions == 0

    assert all(_is_strong_single_use(opts) for opts in counting.snapshot_options)
    assert not worker._refused
    assert worker.passed_over == {"read": 3}


def a_row_ended_or_put_off_between_snapshot_and_transaction_is_refused(table: Table) -> None:
    """When another worker claims a row and ends or puts off its check after this
    worker's read found it free, this worker's transaction refuses it by its due time,
    though nobody holds a claim on it any more."""
    table.batch()
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    for key, end, ended in (
        ((table.workspace, "", "", EPOCH), Checked("pending", LATER), "put_off"),
        ((table.workspace, table.key, "daily", TODAY), Checked(), "finished"),
    ):
        left: list[dict[tuple[Any, ...], dict[str, Any]]] = []

        def other_worker_ends(
            key: Any = key, end: Checked = end, ended: str = ended,
            left: list[dict[tuple[Any, ...], dict[str, Any]]] = left,
        ) -> None:
            if not left:
                won = table.worker().claim(key)
                assert won is not None
                assert table.worker().finish(won, end) == ended
                left.append(table.rows())

        counting = _CountingDatabase(table.database, before_transaction=other_worker_ends)
        late = SpannerSettleFollowups(counting, param_types, clock=lambda: table.now)
        assert late.claim(key) is None, ended
        assert counting.snapshots == 1 and counting.transactions == 1
        assert late.passed_over == {"transaction": 1} and not late._refused
        assert table.rows() == left[0]


def a_claim_whose_read_fails_is_refused(table: Table) -> None:
    """A failed read before the transaction is the claim's failure, and the row is
    refused as for a failed transaction."""
    table.batch()
    key = (table.workspace, "", "", EPOCH)
    counting = _CountingDatabase(table.database, snapshot_fails=RuntimeError("store unavailable"))
    worker = SpannerSettleFollowups(counting, param_types, clock=lambda: table.now)
    try:
        worker.claim(key)
    except RuntimeError:
        pass
    else:
        raise AssertionError("the failed read was not raised")
    assert counting.transactions == 0
    assert worker._refused == {key: table.now}
    assert not worker.passed_over


CASES = (
    a_claim_takes_what_has_waited_longest, a_claim_holds_its_row_until_it_runs_out,
    a_claim_has_no_other_row_of_its_key,
    what_a_claim_ran_out_on_goes_behind_the_rest, those_due_since_one_moment_have_one_order,
    a_finished_row_keeps_what_it_knows, a_window_that_was_told_of_is_checked_no_more,
    what_the_settle_path_told_of_is_checked_no_more, a_check_put_off_is_due_again_later,
    the_half_of_a_check_that_was_made_is_not_put_off_with_the_other, a_check_answers_for_no_settle_after_its_claim,
    a_batch_before_the_claim_is_checked_with_it, a_batch_during_a_check_is_checked_after_it,
    a_row_asked_again_waits_before_it_is_claimed_again,
    a_batch_at_no_cost_asks_for_no_refill, batches_on_both_sides_of_midnight_are_two_rows, a_check_of_a_window_that_is_no_clocks_ends_too, two_that_look_at_once_do_not_both_claim,
    a_row_that_is_gone_is_nobodys,
    a_stalled_claim_ends_nothing_that_was_asked_for_since,
    burst_followups_across_turned_days_drain_cleanly,
    a_row_claimed_by_another_worker_is_refused_without_a_transaction,
    a_free_due_row_is_claimed_with_one_transaction,
    a_row_asked_for_again_since_a_look_is_not_claimed_from_that_look,
    a_row_claimed_between_snapshot_and_transaction_is_refused,
    a_row_not_yet_due_or_missing_is_refused_without_a_transaction,
    a_row_ended_or_put_off_between_snapshot_and_transaction_is_refused,
    a_claim_whose_read_fails_is_refused,
)
