"""The checks that follow the settles a lease's auditor wrote, as rows
(docs/design/fast-admission-terminals.md, section 4.5).

The auditor asks for them in the commit that writes a batch of settles
(fastpath/internal/store/followup.go): one row a workspace, for its refill
check and its milestone, and one a key and window instance, for its budget
check. services/settle_followup_drain.py makes them. Here a worker finds the rows
that are due, claims those of one check, and ends it.

A claim writes an id on its rows that is never used again, and when it runs out,
after which another worker may claim them. Only the id lets a worker touch a row
again, or send its email (holds). One whose claim ran out goes behind those that have
been due since before it did, and so does one that the store did not let this worker
claim. The batch that finds a claimed row leaves the claim and adds to the
generation, so its worker sees that there is more to check and leaves the row due.
No worker has a claim on a row but while it makes that row's check, so a check that
takes long is in no other's way.

A key's row is also where both paths that tell its owner of a budget write that
they did (told): the settle path's email is then not sent again for the auditor.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

from trusted_router.storage_gcp_io import run_in_transaction_with_retry

# How long a claim holds its rows.
CLAIM_SECONDS = 300

_TABLE = "tr_settle_followup"
_KEY = ("workspace_id", "key_hash", "spend_window", "window_start")
_COLUMNS = (
    *_KEY, "generation", "due_at", "pending_since", "claim_id", "claimed_until", "refill_generation",
    "model", "provider", "called_at", "total", "alerted",
)
_WRITTEN = (
    *_KEY, "due_at", "pending_since", "claim_id", "claimed_until", "refill_generation", "called_at", "alerted",
)
_TOLD = (*_KEY, "generation", "due_at", "pending_since", "total", "alerted")

# The rows that may be claimed, first the one that could have been for longest: a
# check that takes longer than its claim, each time that it is made, is then in the
# way of no other. Those of one moment have one order, so that each look finds those
# that the last one did. The index holds the pending rows alone, so reading it whole
# reads no more than waits.
_DUE_SQL = (
    "SELECT workspace_id, key_hash, spend_window, window_start, due_at, "
    "GREATEST(due_at, COALESCE(claimed_until, due_at)) AS since "
    "FROM tr_settle_followup@{FORCE_INDEX=tr_settle_followup_by_due} "
    "WHERE due_shard IS NOT NULL AND due_at IS NOT NULL AND due_at <= @now "
    "AND (claimed_until IS NULL OR claimed_until <= @now) "
    "ORDER BY since, workspace_id, key_hash, spend_window, window_start LIMIT @limit"
)

Key = tuple[str, str, str, datetime]


class Due(NamedTuple):
    """A row that may be claimed, and could have been since, or since the store refused
    this worker its claim."""

    key: Key
    due_at: datetime
    since: datetime
    refused: bool = False


@dataclass(frozen=True)
class Followup:
    """A row as its claim found it. With no key_hash it is its workspace's: it has
    the generation whose refill is to be checked, if one is, and the model,
    provider and time of the settle whose milestones are to be recorded, with no
    time if none is. A key's has its total in the window instance."""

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
    """The rows of one check, of which there is one at least."""

    id: str
    at: datetime
    until: datetime
    rows: tuple[Followup, ...]


@dataclass(frozen=True)
class Checked:
    """What became of a row's check. With nothing failed it was made; else that is
    why not, and it is made again after retry_after."""

    row: Followup
    failed: str = ""
    retry_after: timedelta = timedelta(0)
    # Which of a workspace's two were made, whatever else failed: they are not made
    # again.
    refilled: bool = False
    recorded: bool = False
    # Whether a key's owner was told of the row's window instance, which is then
    # never checked again.
    told: bool = False


# What finish did with a row: "asked_again" when a batch landed meanwhile, which
# left it due, and "lost" when the claim had run out and another worker has the row,
# or has finished it.
Ended = Literal["finished", "put_off", "asked_again", "lost"]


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
        # The due rows that the store did not let this worker claim, and when it last
        # tried.
        self._refused: dict[Key, datetime] = {}

    def due(self, *, limit: int) -> list[Due]:
        """The rows that may be claimed, those first that could have been for longest, or
        whose claim the store refused this worker the longest ago: one that it always
        refuses is then in the way of no other."""
        found, refused = [], {}
        with self._database.snapshot() as snapshot:
            for *key, due_at, since in snapshot.execute_sql(
                _DUE_SQL, params={"now": self.clock(), "limit": limit + len(self._refused)},
                param_types={"now": self._pt.TIMESTAMP, "limit": self._pt.INT64},
            ):
                row = Due(tuple(key), due_at, since)
                if (at := self._refused.get(row.key)) is not None:
                    refused[row.key] = at
                    row = row._replace(since=max(since, at), refused=True)
                found.append(row)
        self._refused = refused
        return sorted(found, key=lambda row: row.since)[:limit]

    def claim(self, keys: list[Key]) -> Claim | None:
        """Claim those of the rows that may still be. None if none may: another worker
        has them, or has ended their check."""
        now = self.clock()
        claim_id = secrets.token_hex(16)
        until = now + timedelta(seconds=CLAIM_SECONDS)

        def txn(transaction: Any) -> tuple[Followup, ...]:
            rows = [row for row in self._read(transaction, keys)
                    if row["due_at"] is not None and row["due_at"] <= now
                    and (row["claimed_until"] is None or row["claimed_until"] <= now)]
            self._write(transaction, [{**row, "claim_id": claim_id, "claimed_until": until} for row in rows])
            return tuple(
                Followup(
                    workspace_id=row["workspace_id"], key_hash=row["key_hash"], window=row["spend_window"],
                    window_start=row["window_start"], generation=row["generation"], due_at=row["due_at"],
                    pending_since=row["pending_since"],
                    refill_generation=row["refill_generation"], model=row["model"] or "",
                    provider=row["provider"] or "", called_at=row["called_at"], total=row["total"] or 0,
                )
                for row in rows
            )

        try:
            rows = self._run(txn)
        except Exception:
            self._refused.update(dict.fromkeys(keys, now))
            raise
        for key in keys:
            self._refused.pop(key, None)
        return Claim(claim_id, now, until, rows) if rows else None

    def holds(self, claim: Claim) -> bool:
        """Whether its rows are all still its own, and nobody was told of any of them
        since."""
        keys = [row.key for row in claim.rows]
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
        """End the check of each of the claim's rows, in one transaction, and only under
        the claim. Returns what it did with each, in the claim's order."""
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
                ended.append(_end(row, claimed, ends[claimed.key], now))
                changed.append(row)
            self._write(transaction, changed)
            return ended

        return self._run(txn)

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


def _end(row: dict[str, Any], claimed: Followup, end: Checked, now: datetime) -> Ended:
    """Write the end of a claimed row's check in what the row says now."""
    # A batch can have asked for either again since, of a later settle.
    if end.refilled and row["refill_generation"] == claimed.refill_generation:
        row["refill_generation"] = None
    if end.recorded and row["called_at"] == claimed.called_at:
        row["called_at"] = None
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
