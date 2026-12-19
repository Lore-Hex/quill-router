"""tr_settle_followup for tests: the rows as a batch of the auditor's leaves them,
a database that holds only them, and what must hold of the claims on either that
or a real one (test_settle_followup_drain, conformance/test_settle_followups_native).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
        due = [row for row in self.rows.values() if row["due_at"] is not None and row["due_at"] <= params["now"]]
        due.sort(key=lambda row: row["due_at"])
        return [tuple(row[name] for name in (*_KEY, "due_at")) for row in due[:params["limit"]]]

    def read(self, table: str, columns: tuple[str, ...], keyset: Any) -> list[tuple[Any, ...]]:
        assert table == "tr_settle_followup"
        keys = list(self.rows) if keyset.all_ else [tuple(key) for key in keyset.keys]
        return [tuple(self.rows[key][name] for name in columns) for key in keys if key in self.rows]

    def insert_or_update(self, table: str, columns: tuple[str, ...], values: list[list[Any]]) -> None:
        for row in (dict(zip(columns, each, strict=True)) for each in values):
            self.rows.setdefault(tuple(row[name] for name in _KEY), {}).update(row)

    def update(self, table: str, columns: tuple[str, ...], values: list[list[Any]]) -> None:
        assert all(tuple(dict(zip(columns, each, strict=True))[name] for name in _KEY) in self.rows for each in values)
        self.insert_or_update(table, columns, values)

    def delete(self, table: str, keyset: Any) -> None:
        for key in keyset.keys:
            self.rows.pop(tuple(key), None)


class Meanwhile:
    """A database on which act happens between the next look for what is due and
    the transaction that claims it."""

    def __init__(self, database: Any, act: Callable[[], Any]) -> None:
        self._database, self._act = database, act

    @contextmanager
    def snapshot(self) -> Iterator[Any]:
        with self._database.snapshot() as snapshot:
            yield snapshot
        self._act()

    def run_in_transaction(self, *args: Any, **options: Any) -> Any:
        return self._database.run_in_transaction(*args, **options)


class Table:
    """The table of a database, a clock, and the workers that claim from it."""

    def __init__(self, database: Any, workspace: str = "ws-1", key: str = "kh-1") -> None:
        self.database, self.now, self.workspace, self.key = database, NOW, workspace, key
        self.queue = self.worker()

    def worker(self, database: Any = None) -> SpannerSettleFollowups:
        return SpannerSettleFollowups(database or self.database, param_types, clock=lambda: self.now)

    def rows(self) -> dict[tuple[Any, ...], dict[str, Any]]:
        with self.database.snapshot() as snapshot:
            found = [dict(zip(_COLUMNS, row, strict=True))
                     for row in snapshot.read("tr_settle_followup", _COLUMNS, KeySet(all_=True))]
        return {tuple(row[name] for name in _KEY): row for row in found if row["workspace_id"] == self.workspace}

    def row(self, window: str = "", start: dt.datetime = EPOCH) -> dict[str, Any] | None:
        return self.rows().get((self.workspace, self.key if window else "", window, start))

    def batch(
        self, *, windows: dict[tuple[str, dt.datetime], int] | None = None, workspace: bool = True,
        model: str = "a/x", provider: str = "a", called_at: dt.datetime | None = None,
    ) -> None:
        """What the auditor's commit does (fastpath/internal/store/followup.go,
        whose own tests hold it): it bumps the generation of what it finds,
        keeps a claim, and makes due at once what nobody has."""
        def txn(transaction: Any) -> None:
            asked: dict[tuple[Any, ...], dict[str, Any]] = {}
            if workspace:
                asked[self.workspace, "", "", EPOCH] = {
                    "model": model, "provider": provider, "called_at": called_at or self.now, "total": None}
            for (window, start), total in (windows or {}).items():
                asked[self.workspace, self.key, window, start] = {
                    "model": None, "provider": None, "called_at": None, "total": total}
            read = transaction.read("tr_settle_followup", _COLUMNS, KeySet(keys=[list(key) for key in asked]))
            found = {tuple(row[:4]): dict(zip(_COLUMNS, row, strict=True)) for row in read}
            values = []
            for key, says in asked.items():
                was = found.get(key)
                row = {
                    **dict(zip(_KEY, key, strict=True)), **says, "generation": 1 + (was["generation"] if was else 0),
                    "pending_since": (was and was["pending_since"]) or self.now, "claim_id": None, "attempts": 0,
                    "due_at": self.now}
                if was and was["total"] is not None:
                    row["total"] = max(was["total"], says["total"])
                if was and was["claim_id"] is not None:
                    row.update({name: was[name] for name in ("claim_id", "due_at", "attempts")})
                elif was and was["due_at"] is not None:
                    row["due_at"] = min(was["due_at"], self.now)
                values.append([row[name] for name in _COLUMNS])
            transaction.insert_or_update("tr_settle_followup", _COLUMNS, values)

        self.database.run_in_transaction(txn)

    def claimed(self, limit: int = 50) -> Claim:
        claim = self.queue.claim(limit=limit)
        assert claim is not None
        return claim


def _only(claim: Claim) -> Followup:
    (row,) = claim.rows
    return row


def _all(claim: Claim) -> list[Checked]:
    return [Checked(row) for row in claim.rows]


def a_claim_takes_what_has_waited_longest(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    table.now += dt.timedelta(seconds=1)
    table.batch(model="b/y", provider="b")
    table.now += dt.timedelta(seconds=1)
    table.batch(windows={("weekly", TODAY): 9}, workspace=False)
    claim = table.claimed(limit=2)
    assert claim.due_since == NOW and claim.until == table.now + LEASE
    by_window = {row.window: row for row in claim.rows}
    assert by_window == {
        "daily": Followup(table.workspace, table.key, "daily", TODAY, 1, NOW, total=7),
        "": Followup(table.workspace, "", "", EPOCH, 1, NOW + dt.timedelta(seconds=1), model="b/y", provider="b",
                     called_at=NOW + dt.timedelta(seconds=1)),
    }
    other = table.claimed(limit=2)
    assert _only(other).window == "weekly" and other.id != claim.id
    assert table.queue.claim(limit=2) is None


def a_claim_holds_its_rows_until_it_runs_out(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7})
    first = table.claimed()
    table.now = first.until - dt.timedelta(microseconds=1)
    assert table.queue.claim(limit=50) is None
    table.now = first.until
    second = table.claimed()
    assert {row.key for row in second.rows} == {row.key for row in first.rows} and second.id != first.id
    # The first worker's are another's now, whatever it found.
    before = table.rows()
    late = [Checked(row, dt.timedelta(minutes=5)) if row.window else Checked(row) for row in first.rows]
    assert table.queue.finish(first, late) == ["lost", "lost"] and table.rows() == before
    assert table.queue.finish(second, _all(second)) == ["finished", "finished"]
    # Nor once those are gone, or finished.
    before = table.rows()
    assert table.queue.finish(first, late) == ["lost", "lost"] and table.rows() == before


def a_finished_key_row_is_gone_and_a_workspaces_keeps_its_generation(table: Table) -> None:
    for generation in (1, 2):
        table.batch(windows={("daily", TODAY): 7})
        claim = table.claimed()
        assert {row.window: row.generation for row in claim.rows} == {"": generation, "daily": 1}
        assert table.queue.finish(claim, _all(claim)) == ["finished", "finished"]
        (row,) = table.rows().values()
        assert (row["key_hash"], row["generation"], row["due_at"], row["pending_since"], row["claim_id"]) == (
            "", generation, None, None, None)
        assert table.queue.claim(limit=50) is None


def a_check_put_off_is_due_again_later(table: Table) -> None:
    table.batch()
    wait = dt.timedelta(minutes=5)
    for attempts, counted in ((1, True), (1, False), (2, True)):
        claim = table.claimed()
        assert table.queue.finish(claim, [Checked(_only(claim), wait, counted)]) == ["put_off"]
        row = table.row()
        assert row is not None and (row["attempts"], row["due_at"], row["pending_since"], row["claim_id"]) == (
            attempts, table.now + wait, NOW, None)
        table.now += wait - dt.timedelta(microseconds=1)
        assert table.queue.claim(limit=50) is None
        table.now += dt.timedelta(microseconds=1)
    assert _only(table.claimed()).attempts == 2
    # What the next batch asks for does not wait for it, and starts anew.
    table.now += LEASE
    claim = table.claimed()
    table.queue.finish(claim, [Checked(_only(claim), wait)])
    table.batch()
    again = _only(table.claimed())
    assert (again.generation, again.attempts, again.pending_since) == (2, 0, NOW)


def a_batch_before_the_claim_is_checked_with_it(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7}, model="a/x")
    table.now += dt.timedelta(seconds=3)
    table.batch(windows={("daily", TODAY): 9}, model="b/y")
    claim = table.claimed()
    assert {row.window: (row.generation, row.model, row.total, row.pending_since) for row in claim.rows} == {
        "": (2, "b/y", 0, NOW), "daily": (2, "", 9, NOW)}
    assert table.queue.finish(claim, _all(claim)) == ["finished", "finished"]


def a_batch_during_a_check_is_checked_after_it(table: Table) -> None:
    for made in (True, False):
        table.batch(windows={("daily", TODAY): 7})
        claim = table.claimed()
        assert table.queue.finish(claim, [Checked(row, dt.timedelta(0)) for row in claim.rows]) == ["put_off"] * 2
        claim = table.claimed()
        assert {row.attempts for row in claim.rows} == {1}
        table.now += dt.timedelta(seconds=2)
        table.batch(windows={("daily", TODAY): 9})
        # Nobody else takes it meanwhile.
        assert table.queue.claim(limit=50) is None
        table.now += dt.timedelta(seconds=2)
        ends = [Checked(row, None if made else dt.timedelta(minutes=5)) for row in claim.rows]
        assert table.queue.finish(claim, ends) == ["asked_again", "asked_again"]
        again = table.claimed()
        since = table.now if made else claim.rows[0].pending_since
        assert {(row.attempts, row.pending_since) for row in again.rows} == {(0, since)}
        assert {row.key: row.generation for row in again.rows} == {row.key: row.generation + 1 for row in claim.rows}
        assert {row.total for row in again.rows if row.window} == {9}
        assert table.queue.finish(again, _all(again)) == ["finished", "finished"]


def batches_on_both_sides_of_midnight_are_two_rows(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 1_200, ("monthly", TODAY.replace(day=1)): 1_200})
    table.now = TOMORROW + dt.timedelta(seconds=1)
    table.batch(windows={("daily", TOMORROW): 3, ("monthly", TODAY.replace(day=1)): 1_203})
    claim = table.claimed()
    assert {(row.window, row.window_start): row.total for row in claim.rows if row.window} == {
        ("daily", TODAY): 1_200, ("daily", TOMORROW): 3, ("monthly", TODAY.replace(day=1)): 1_203}


def two_that_look_at_once_do_not_both_claim(table: Table) -> None:
    table.batch(windows={("daily", TODAY): 7})
    won: list[Claim] = []
    late = table.worker(Meanwhile(table.database, lambda: won.append(table.claimed())))
    claim = late.claim(limit=50)
    assert claim is not None and claim.rows == () and len(won[0].rows) == 2
    assert late.finish(claim, []) == []
    # One that was finished in between, and so is gone or asks for nothing.
    table.batch(windows={("daily", TODAY): 7})
    table.queue.finish(won[0], _all(won[0]))

    def whole() -> None:
        taken = table.claimed()
        assert set(table.queue.finish(taken, _all(taken))) == {"finished"}

    claim = table.worker(Meanwhile(table.database, whole)).claim(limit=50)
    assert claim is not None and claim.rows == ()


def _a_stalled_worker_and_a_row_written_anew(table: Table) -> Claim:
    table.batch(windows={("daily", TODAY): 7}, workspace=False)
    stalled = table.claimed()
    table.now = stalled.until
    other = table.claimed()
    assert table.queue.finish(other, _all(other)) == ["finished"] and not table.rows()
    table.batch(windows={("daily", TODAY): 9}, workspace=False)
    row = table.row("daily", TODAY)
    assert row is not None and row["generation"] == _only(stalled).generation == 1
    return stalled


def _its_check_is_still_made(table: Table) -> None:
    claim = table.claimed()
    assert _only(claim).total == 9 and table.queue.finish(claim, _all(claim)) == ["finished"]


def a_stalled_claim_cannot_finish_a_rewritten_key_row(table: Table) -> None:
    stalled = _a_stalled_worker_and_a_row_written_anew(table)
    before = table.rows()
    assert table.queue.finish(stalled, _all(stalled)) == ["lost"] and table.rows() == before
    _its_check_is_still_made(table)


def a_stalled_claim_cannot_requeue_a_rewritten_key_row(table: Table) -> None:
    stalled = _a_stalled_worker_and_a_row_written_anew(table)
    before = table.rows()
    assert table.queue.finish(stalled, [Checked(_only(stalled), dt.timedelta(minutes=5))]) == ["lost"]
    assert table.rows() == before
    # Nor one that another worker has.
    held = table.claimed()
    assert table.queue.finish(stalled, [Checked(_only(stalled), dt.timedelta(minutes=5))]) == ["lost"]
    assert table.queue.finish(held, [Checked(_only(held), dt.timedelta(0))]) == ["put_off"]
    _its_check_is_still_made(table)


CASES = (
    a_claim_takes_what_has_waited_longest, a_claim_holds_its_rows_until_it_runs_out,
    a_finished_key_row_is_gone_and_a_workspaces_keeps_its_generation, a_check_put_off_is_due_again_later,
    a_batch_before_the_claim_is_checked_with_it, a_batch_during_a_check_is_checked_after_it,
    batches_on_both_sides_of_midnight_are_two_rows, two_that_look_at_once_do_not_both_claim,
)
