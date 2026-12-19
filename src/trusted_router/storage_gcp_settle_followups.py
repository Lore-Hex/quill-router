"""The checks that follow the settles a lease's auditor wrote, as rows
(docs/design/fast-admission-terminals.md, section 4.5).

The auditor asks for them in the commit that writes a batch of settles
(fastpath/internal/store/followup.go): one row a workspace, for its refill
check and its milestone, and one a key and window instance, for its budget
check. services/settle_followup_drain.py makes them. Here a worker claims rows,
and ends each one's check.

A claim writes an id on its rows that is never used again, and when it runs out,
after which another worker may claim them. Only the id lets a worker touch a row
again, take the payment its check is for (refill_asked) or send its email
(holds). A row keeps its place among the due ones while it is claimed. The batch
that finds a claimed row leaves the claim and adds to the generation, so its
worker sees that there is more to check and leaves the row due.

A key's row is also where both paths that tell its owner of a budget write that
they did (told): the settle path's email is then not sent again for the auditor.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from trusted_router.storage_gcp_io import run_in_transaction_with_retry

# How long a claim holds its rows.
CLAIM_SECONDS = 300

_TABLE = "tr_settle_followup"
_KEY = ("workspace_id", "key_hash", "spend_window", "window_start")
_COLUMNS = (
    *_KEY, "generation", "due_at", "pending_since", "claim_id", "claimed_until", "refill_generation",
    "model", "provider", "called_at", "total", "alerted",
)
_WRITTEN = (*_KEY, "due_at", "pending_since", "claim_id", "claimed_until", "refill_generation", "alerted")
_TOLD = (*_KEY, "generation", "due_at", "pending_since", "total", "alerted")

# The rows that may be claimed, longest due first. The index holds the pending
# rows alone, so reading it whole reads no more than waits.
_DUE_SQL = (
    "SELECT workspace_id, key_hash, spend_window, window_start "
    "FROM tr_settle_followup@{FORCE_INDEX=tr_settle_followup_by_due} "
    "WHERE due_shard IS NOT NULL AND due_at IS NOT NULL AND due_at <= @now "
    "AND (claimed_until IS NULL OR claimed_until <= @now) "
    "ORDER BY due_at LIMIT @limit"
)

Key = tuple[str, str, str, datetime]


@dataclass(frozen=True)
class Followup:
    """A row as its claim found it. With no key_hash it is its workspace's, and
    has the latest settle's model, provider and time, and the generation whose
    refill is to be checked, if one is; a key's has its total in the window
    instance."""

    workspace_id: str
    key_hash: str
    window: str
    window_start: datetime
    generation: int
    due_at: datetime
    pending_since: datetime
    refill_generation: int | None = None
    model: str = ""
    provider: str = ""
    called_at: datetime | None = None
    total: int = 0

    @property
    def key(self) -> Key:
        return self.workspace_id, self.key_hash, self.window, self.window_start


@dataclass(frozen=True)
class Claim:
    id: str
    until: datetime
    rows: tuple[Followup, ...]


@dataclass(frozen=True)
class Checked:
    """What became of a row's check. With nothing failed it was made; else that is
    why not, and it is made again after retry_after."""

    row: Followup
    failed: str = ""
    retry_after: timedelta = timedelta(0)
    # The latest generation whose refill check is made, whatever else failed: it
    # is not made again.
    refilled: int | None = None
    # Whether a key's owner was told of the row's window instance, which is then
    # never checked again.
    told: bool = False


# What finish did with a row: "asked_again" when a batch landed meanwhile, which
# left it due; "unmade" when its check was not come to, which left it as it was;
# and "lost" when the claim had run out and another worker has the row, or has
# finished it.
Ended = Literal["finished", "put_off", "asked_again", "unmade", "lost"]


def settle_followups() -> SpannerSettleFollowups:
    """The rows of this process's store."""
    from trusted_router.storage import STORE

    database = getattr(STORE, "_database", None)
    param_types = getattr(STORE, "_param_types", None)
    if database is None or param_types is None:
        raise RuntimeError("the settle follow-ups require the Spanner store")
    return SpannerSettleFollowups(database, param_types)


class SpannerSettleFollowups:
    def __init__(
        self, database: Any, param_types: Any, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._database = database
        self._pt = param_types
        self.clock = clock

    def claim(self, *, limit: int) -> Claim | None:
        """Claim the rows that have been due longest. None if none is due; a
        claim of fewer than limit is of all that were."""
        now = self.clock()
        with self._database.snapshot() as snapshot:
            due = [tuple(row) for row in snapshot.execute_sql(
                _DUE_SQL, params={"now": now, "limit": limit},
                param_types={"now": self._pt.TIMESTAMP, "limit": self._pt.INT64},
            )]
        if not due:
            return None
        claim_id = secrets.token_hex(16)
        until = now + timedelta(seconds=CLAIM_SECONDS)

        def txn(transaction: Any) -> tuple[Followup, ...]:
            rows = [row for row in self._read(transaction, due)
                    if row["due_at"] is not None and row["due_at"] <= now
                    and (row["claimed_until"] is None or row["claimed_until"] <= now)]
            self._write(transaction, [{**row, "claim_id": claim_id, "claimed_until": until} for row in rows])
            return tuple(
                Followup(
                    workspace_id=row["workspace_id"], key_hash=row["key_hash"], window=row["spend_window"],
                    window_start=row["window_start"], generation=row["generation"], due_at=row["due_at"],
                    pending_since=row["pending_since"] or row["due_at"],
                    refill_generation=row["refill_generation"], model=row["model"] or "",
                    provider=row["provider"] or "", called_at=row["called_at"], total=row["total"] or 0,
                )
                for row in rows
            )

        return Claim(claim_id, until, self._run(txn))

    def refill_asked(self, transaction: Any, claim: Claim, row: Followup) -> int | None:
        """The latest generation of a workspace's row whose refill check is to be
        made, as the transaction has it, and none if the row is not the claim's any
        more. Every charge up to that generation, and no later one, is in a balance
        that the transaction reads, as each batch writes both."""
        found = transaction.read(_TABLE, ("claim_id", "refill_generation"), self._keys([row.key]))
        return next((generation for claim_id, generation in found if claim_id == claim.id), None)

    def holds(self, claim: Claim, rows: Iterable[Followup]) -> bool:
        """Whether the rows are all still the claim's, and nobody was told of any of
        them since."""
        keys = [row.key for row in rows]
        with self._database.snapshot() as snapshot:
            found = [tuple(row) for row in snapshot.read(_TABLE, ("claim_id", "alerted"), self._keys(keys))]
        return found == [(claim.id, False)] * len(keys)

    def told(self, workspace_id: str, key_hash: str, totals: Iterable[tuple[str, datetime, int]]) -> None:
        """Write that the settle path has told the key's owner that it is over its
        budget in these window instances, so that the drain does not."""
        of = {(workspace_id, key_hash, window, start): total for window, start, total in totals}

        def txn(transaction: Any) -> None:
            found = {tuple(row[:len(_KEY)]): row[-1] for row in transaction.read(
                _TABLE, (*_KEY, "generation"), self._keys(of))}
            transaction.insert_or_update(
                _TABLE, _TOLD, [[*key, found.get(key, 0), None, None, total, True] for key, total in of.items()])

        self._run(txn)

    def finish(self, claim: Claim, checked: Iterable[Checked]) -> list[Ended]:
        """End the checks of the claim's rows, in one transaction, each only under
        its claim. Returns what it did with each, in the claim's order. A row
        with no end is let go, and is first in line again."""
        ends = {end.row.key: end for end in checked}
        now = self.clock()

        def txn(transaction: Any) -> list[Ended]:
            found = {tuple(row[name] for name in _KEY): row
                     for row in self._read(transaction, [row.key for row in claim.rows])}
            ended: list[Ended] = []
            changed: list[dict[str, Any]] = []
            for claimed in claim.rows:
                row = found.get(claimed.key)
                if row is None or row["claim_id"] != claim.id:
                    ended.append("lost")
                    continue
                row.update(claim_id=None, claimed_until=None)
                ended.append(_end(row, claimed, ends.get(claimed.key), now))
                changed.append(row)
            self._write(transaction, changed)
            return ended

        return self._run(txn) if claim.rows else []

    def _run(self, txn: Callable[[Any], Any]) -> Any:
        return run_in_transaction_with_retry(self._database, txn, transaction_tag="app=settle-followups")

    @staticmethod
    def _keys(keys: Iterable[Key]) -> Any:
        from google.cloud.spanner_v1 import KeySet

        return KeySet(keys=[list(key) for key in keys])

    def _read(self, transaction: Any, keys: list[Key]) -> list[dict[str, Any]]:
        rows = transaction.read(_TABLE, _COLUMNS, self._keys(keys))
        return [dict(zip(_COLUMNS, row, strict=True)) for row in rows]

    @staticmethod
    def _write(transaction: Any, rows: list[dict[str, Any]]) -> None:
        if rows:
            transaction.update(_TABLE, _WRITTEN, [[row[name] for name in _WRITTEN] for row in rows])


def _end(row: dict[str, Any], claimed: Followup, end: Checked | None, now: datetime) -> Ended:
    """Write the end of a claimed row's check in what the row says now."""
    if end is None:
        return "unmade"
    if end.refilled is not None and (row["refill_generation"] or 0) <= end.refilled:
        # Else a batch has asked for another since.
        row["refill_generation"] = None
    if end.told or row["alerted"]:
        row.update(alerted=True, due_at=None, pending_since=None)
        return "finished"
    again = row["generation"] != claimed.generation
    if not end.failed:
        row.update(due_at=None, pending_since=None)
    if again:
        row.update(due_at=now, pending_since=row["pending_since"] or now)
        return "asked_again"
    if end.failed:
        row["due_at"] = now + end.retry_after
        return "put_off"
    return "finished"
