"""The checks that follow the settles a lease's auditor wrote, as rows
(docs/design/fast-admission-terminals.md, section 4.5).

The auditor asks for them in the commit that writes a batch of settles
(fastpath/internal/store/followup.go): one row a workspace, for its refill
check and its milestone, and one a key and window instance, for its budget
check. services/settle_followup_drain.py makes them. Here a worker claims rows,
and puts each off or finishes it.

A claim writes an id on its rows that is never used again, and moves due_at to
when it runs out, after which another worker may claim them. Only the id lets a
worker touch a row again: a key's row is deleted once it is finished, and a
later batch can write the same row anew, at the same generation. The batch
that finds a claimed row leaves the claim and bumps the generation, so its
worker sees that there is more to check and leaves the row due.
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
    *_KEY, "generation", "due_at", "pending_since", "claim_id", "attempts", "model", "provider", "called_at", "total",
)

# The rows that may be claimed, longest due first. The index holds the pending
# rows alone, so reading it whole reads no more than waits.
_DUE_SQL = (
    "SELECT workspace_id, key_hash, spend_window, window_start, due_at "
    "FROM tr_settle_followup@{FORCE_INDEX=tr_settle_followup_by_due} "
    "WHERE due_shard IS NOT NULL AND due_at IS NOT NULL AND due_at <= @now "
    "ORDER BY due_at LIMIT @limit"
)

Key = tuple[str, str, str, datetime]


@dataclass(frozen=True)
class Followup:
    """A row as its claim found it. With no key_hash it is its workspace's, and
    has the latest settle's model, provider and time; a key's has its total in
    the window instance."""

    workspace_id: str
    key_hash: str
    window: str
    window_start: datetime
    generation: int
    pending_since: datetime
    attempts: int = 0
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
    # When the row that waited longest for this claim was due.
    due_since: datetime


@dataclass(frozen=True)
class Checked:
    """What became of a row's check: made, or put off for retry_after."""

    row: Followup
    retry_after: timedelta | None = None
    # Whether putting it off is one of the row's attempts.
    counted: bool = True


# What finish did with a row: "asked_again" when a batch landed meanwhile, which
# left it due, and "lost" when the claim had run out and another worker has the
# row, or has finished it.
Ended = Literal["finished", "put_off", "asked_again", "lost"]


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
            due = list(snapshot.execute_sql(
                _DUE_SQL, params={"now": now, "limit": limit},
                param_types={"now": self._pt.TIMESTAMP, "limit": self._pt.INT64},
            ))
        if not due:
            return None
        claim_id = secrets.token_hex(16)
        until = now + timedelta(seconds=CLAIM_SECONDS)

        def txn(transaction: Any) -> tuple[Followup, ...]:
            rows = [row for row in self._read(transaction, [tuple(row[:4]) for row in due])
                    if row["due_at"] is not None and row["due_at"] <= now]
            self._write(transaction, [{**row, "claim_id": claim_id, "due_at": until} for row in rows])
            return tuple(
                Followup(
                    workspace_id=row["workspace_id"], key_hash=row["key_hash"], window=row["spend_window"],
                    window_start=row["window_start"], generation=row["generation"],
                    pending_since=row["pending_since"] or now, attempts=row["attempts"], model=row["model"] or "",
                    provider=row["provider"] or "", called_at=row["called_at"], total=row["total"] or 0,
                )
                for row in rows
            )

        return Claim(claim_id, until, self._run(txn), due[0][4])

    def finish(self, claim: Claim, checked: Iterable[Checked]) -> list[Ended]:
        """End the rows' checks, in one transaction, each only under its claim."""
        ends = list(checked)
        now = self.clock()

        def txn(transaction: Any) -> list[Ended]:
            found = {tuple(row[name] for name in _KEY): row
                     for row in self._read(transaction, [end.row.key for end in ends])}
            ended: list[Ended] = []
            changed: list[dict[str, Any]] = []
            made: list[Key] = []
            for end in ends:
                row = found.get(end.row.key)
                if row is None or row["claim_id"] != claim.id:
                    ended.append("lost")
                    continue
                row["claim_id"] = None
                if row["generation"] != end.row.generation:
                    row.update(due_at=now, attempts=0)
                    if end.retry_after is None:
                        row["pending_since"] = now
                    ended.append("asked_again")
                elif end.retry_after is not None:
                    row.update(due_at=now + end.retry_after, attempts=row["attempts"] + int(end.counted))
                    ended.append("put_off")
                else:
                    ended.append("finished")
                    if end.row.key_hash:
                        made.append(end.row.key)
                        continue
                    # Kept for its generation, which names the refill checks.
                    row.update(due_at=None, pending_since=None, attempts=0)
                changed.append(row)
            self._write(transaction, changed)
            if made:
                transaction.delete(_TABLE, self._keys(made))
            return ended

        return self._run(txn) if ends else []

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
            columns = (*_KEY, "due_at", "pending_since", "claim_id", "attempts")
            transaction.update(_TABLE, columns, [[row[name] for name in columns] for row in rows])
