"""The checks that follow the settles a lease's auditor wrote, as rows
(docs/design/fast-admission-terminals.md, section 4.5).

The auditor asks for them in the commit that writes a batch of settles
(fastpath/internal/store/followup.go): one row a workspace, for its refill
check and its milestone, and one a key and window instance, for its budget
check. services/settle_followup_drain.py makes them. Here a worker finds the rows
that are due, claims one, and ends its check.

A claim writes an id on its row that is never used again, and when it runs out,
after which another worker may claim it. Only the id lets a worker touch the row
again, or send its email (holds). One whose claim ran out goes behind those that have
been due since before it did, and so does one that the store did not let this worker
claim. Every control process looks at the same rows, so each waits its own turn for
one (Due.turn). The batch that finds a claimed row leaves the claim and adds to the
generation, so its worker sees that there is more to check and leaves the row due.
No worker has a claim on a row but while it makes that row's check, so a check that
takes long is in no other's way.

A key's row is also where both paths that tell its owner of a budget write that
they did (told): the settle path's email is then not sent again for the auditor.
"""

from __future__ import annotations

import hashlib
import math
import secrets
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

from trusted_router.storage_gcp_io import run_in_transaction_with_retry

# How long a claim holds its rows.
CLAIM_SECONDS = 300
# How long a row asked for again while it was checked waits before it may be
# claimed again: about a drain pass's interval. A busy workspace's batches ask
# for its row again all the time; without the wait every look of every worker
# claims it again, and those transactions queue on the row with each batch. Its
# next check then takes all that the batches asked meanwhile.
ASKED_AGAIN_SECONDS = 5
# How long it takes until every worker may go for a row that may be claimed. The share
# of them that may doubles each second, from one in 2**TURN_SECONDS at once: with a few
# of them or hundreds, one goes for it in some seconds and most often alone, and the
# others then find it claimed. Were they all to go at once, their transactions would
# queue on the row, and the auditor's batches behind them.
TURN_SECONDS = 6
# How many shards tr_settle_followup.due_shard splits pending rows across.
DUE_SHARDS = 16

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
# that the last one did. The apply join reads only the due rows of each shard, by a
# seek on due_shard and due_at <= @now, so rows due later are not read.
_DUE_SQL = (
    "SELECT f.workspace_id, f.key_hash, f.spend_window, f.window_start, f.due_at, "  # noqa: S608 - constant shard count
    "GREATEST(f.due_at, COALESCE(f.claimed_until, f.due_at)) AS since "
    f"FROM UNNEST(GENERATE_ARRAY(0, {DUE_SHARDS - 1})) AS shard "
    "JOIN@{JOIN_METHOD=APPLY_JOIN, FORCE_JOIN_ORDER=TRUE} "
    "tr_settle_followup@{FORCE_INDEX=tr_settle_followup_by_due} AS f "
    "ON f.due_shard = shard "
    "WHERE f.due_shard IS NOT NULL AND f.due_at IS NOT NULL AND f.due_at <= @now "
    "AND (f.claimed_until IS NULL OR f.claimed_until <= @now) "
    "ORDER BY since, f.workspace_id, f.key_hash, f.spend_window, f.window_start LIMIT @limit"
)

# A row by its primary key, locked as it will be written: workers that read it under a
# shared lock and then write abort each other.
_LOCKED_SQL = (
    f"@{{LOCK_SCANNED_RANGES=EXCLUSIVE}} SELECT {', '.join(_COLUMNS)} FROM tr_settle_followup "  # noqa: S608 - constants
    "WHERE workspace_id = @workspace_id AND key_hash = @key_hash AND spend_window = @spend_window "
    "AND window_start = @window_start"
)

Key = tuple[str, str, str, datetime]


class Due(NamedTuple):
    key: Key
    due_at: datetime
    # From when it could be claimed, and from when this worker may go for it.
    since: datetime
    turn: datetime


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
    id: str
    at: datetime
    until: datetime
    row: Followup


@dataclass(frozen=True)
class Checked:
    """What became of a row's check. With nothing failed it was made; else that is
    why not, and it is made again after retry_after."""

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
        self, database: Any, param_types: Any, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        turn_seconds: float = TURN_SECONDS,
    ) -> None:
        self._database = database
        self._pt = param_types
        self.clock = clock
        self._worker = secrets.token_hex(8)
        self._turn_seconds = turn_seconds
        # The due rows that the store did not let this worker claim, and when it last
        # tried. One that was claimed after all is due later than that again.
        self._refused: dict[Key, datetime] = {}
        # The claims that found their row not claimable, by where: in the read before the
        # transaction, or only in the transaction, when another worker took the row in
        # between. The second are what still contend.
        self.passed_over: Counter[str] = Counter()

    def due(self, *, limit: int) -> list[Due]:
        """The rows that may be claimed, the one that could have been for longest first,
        whether or not this worker's turn for them has come. One that the store refused
        this worker counts from when it did: one that it always refuses is then in the
        way of no other."""
        now, found, refused = self.clock(), [], dict[Key, datetime]()
        with self._database.snapshot() as snapshot:
            for *key, due_at, since in snapshot.execute_sql(
                _DUE_SQL, params={"now": now, "limit": limit + len(self._refused)},
                param_types={"now": self._pt.TIMESTAMP, "limit": self._pt.INT64},
            ):
                waited = since
                if (at := self._refused.get(tuple(key))) is not None:
                    refused[tuple(key)] = at
                    waited = max(since, at)
                found.append((waited, Due(tuple(key), due_at, since, self._turn(tuple(key), waited))))
        self._refused = refused
        return [row for _, row in sorted(found, key=lambda each: each[0])[:limit]]

    def _turn(self, key: Key, since: datetime) -> datetime:
        """When this worker may go for a row that could be claimed since then: at random
        among the workers, and another each time, but the same at each look."""
        of = hashlib.sha256(repr((self._worker, *key, since)).encode()).digest()
        share = (int.from_bytes(of[:8]) + 1) / 2**64
        return since + timedelta(seconds=max(0.0, self._turn_seconds + math.log2(share)))

    def claim(self, key: Key, since: datetime | None = None) -> Claim | None:
        """None if it may not be claimed any more: another worker has it, or has ended
        its check. With since, as a look found it, None too if it could be claimed only
        from another time on: it was checked and asked for again, and this worker's turn
        for it is another. Reads due_at and claimed_until from a strong snapshot first, without
        locks, so workers whose due list is behind another's claim do not open a locking
        transaction on a row the winner or a settle batch is writing; the transaction
        checks again in case another worker takes the row in between."""
        now = self.clock()
        try:
            with self._database.snapshot() as snapshot:
                found = [tuple(row) for row in snapshot.read(_TABLE, ("due_at", "claimed_until"), self._keys([key]))]
            if not found or not _claimable(found[0][0], found[0][1], now, since):
                self.passed_over["read"] += 1
                return None
            claim_id = secrets.token_hex(16)
            until = now + timedelta(seconds=CLAIM_SECONDS)

            def txn(transaction: Any) -> Followup | None:
                row = self._read(transaction, key)
                if row is None or not _claimable(row["due_at"], row["claimed_until"], now, since):
                    return None
                self._write(transaction, {**row, "claim_id": claim_id, "claimed_until": until})
                return Followup(
                    workspace_id=row["workspace_id"], key_hash=row["key_hash"], window=row["spend_window"],
                    window_start=row["window_start"], generation=row["generation"], due_at=row["due_at"],
                    pending_since=row["pending_since"],
                    refill_generation=row["refill_generation"], model=row["model"] or "",
                    provider=row["provider"] or "", called_at=row["called_at"], total=row["total"] or 0,
                )

            row = self._run(txn, "claim")
        except Exception:
            self._refused[key] = now
            raise
        if row is None:
            self.passed_over["transaction"] += 1
            return None
        return Claim(claim_id, now, until, row)

    def holds(self, claim: Claim) -> bool:
        """Whether nobody has taken its row since, or was told of it: one that has run
        out holds until another claims the row."""
        with self._database.snapshot() as snapshot:
            found = [tuple(row) for row in snapshot.read(_TABLE, ("claim_id", "alerted"), self._keys([claim.row.key]))]
        return found == [(claim.id, False)]

    def told(self, workspace_id: str, key_hash: str, totals: Iterable[tuple[str, datetime, int]]) -> None:
        """Write that the settle path has told the key's owner that it is over its
        budget in these window instances, so that the drain does not."""
        of = {(workspace_id, key_hash, window, start): total for window, start, total in totals}

        def txn(transaction: Any) -> None:
            found = {tuple(row[:len(_KEY)]): row[-1] for row in transaction.read(
                _TABLE, (*_KEY, "generation"), self._keys(of))}
            transaction.insert_or_update(
                _TABLE, _TOLD, [[*key, found.get(key, 0), None, None, total, True] for key, total in of.items()])

        self._run(txn, "told")

    def finish(self, claim: Claim, checked: Checked) -> Ended:
        """End the check of the claim's row, and only under the claim."""
        now = self.clock()

        def txn(transaction: Any) -> Ended:
            row = self._read(transaction, claim.row.key)
            if row is None or row["claim_id"] != claim.id:
                return "lost"
            row.update(claim_id=None, claimed_until=None)
            ended = _end(row, claim.row, checked, now)
            self._write(transaction, row)
            return ended

        return self._run(txn, "finish")

    def _run(self, txn: Callable[[Any], Any], what: str) -> Any:
        # A tag each, so Spanner's statistics tell the claims' aborts from the ends'.
        return run_in_transaction_with_retry(self._database, txn, transaction_tag=f"app=settle-followups-{what}")

    @staticmethod
    def _keys(keys: Iterable[Key]) -> Any:
        from google.cloud.spanner_v1 import KeySet

        return KeySet(keys=[list(key) for key in keys])

    def _read(self, transaction: Any, key: Key) -> dict[str, Any] | None:
        names = dict(zip(_KEY, key, strict=True))
        types = {name: self._pt.TIMESTAMP if name == "window_start" else self._pt.STRING for name in _KEY}
        for row in transaction.execute_sql(_LOCKED_SQL, params=names, param_types=types):
            return dict(zip(_COLUMNS, row, strict=True))
        return None

    @staticmethod
    def _write(transaction: Any, row: dict[str, Any]) -> None:
        transaction.update(_TABLE, _WRITTEN, [[row[name] for name in _WRITTEN]])


def _claimable(
    due_at: datetime | None, claimed_until: datetime | None, now: datetime, since: datetime | None,
) -> bool:
    if due_at is None:
        return False
    could = max(due_at, claimed_until or due_at)
    return could <= now and since in (None, could)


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
        row.update(due_at=now, pending_since=row["pending_since"] or now,
                   claimed_until=now + timedelta(seconds=ASKED_AGAIN_SECONDS))
        return "asked_again"
    if end.failed:
        row["due_at"] = now + end.retry_after
        return "put_off"
    return "finished"
