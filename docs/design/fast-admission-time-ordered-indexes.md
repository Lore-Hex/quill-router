# The indexes that are ordered by time

Status: a design note. Nothing of it is built, and today's load needs none of it.
Each change below is one to production's schema and is asked for by itself. The
limit is described in `fast-admission-load-20000.md`, section 2.

## 1. The limit

A table's rows lie in the order of their key, and one server takes all writes that
go to one place in that order. An index that begins with a time has its newest rows
in one place, so one server takes every write of it, however many nodes the
database has. More nodes, more regions and more shards of a workspace do not help.

Production has five such indexes on tables that every request writes. The load plan
named four. The fifth is on the settle queue, which that test does not use.

| Index | Key | What each request does to it | Who reads it |
|---|---|---|---|
| `tr_generation_by_terminal_at` | the end, newest first, with the whole payload | one row, as large as the generation's own | the delivery check, twice an hour, the newest 5,000 (`clickhouse/verify_spanner_delivery.py`) |
| `tr_reservation_by_expiry` | settled, expiry | one row at the authorize. The settle takes it out and writes another | the reaper, the scan for expired leased requests, and four tools, all for `settled = false` |
| `tr_reservation_by_terminal` | settled, the end, with three amounts | one row | the overrun rollup, once an hour, the last two hours whole (`clickhouse/rollup_reservation_overruns.py`), and a query in `docs/runbook.md` |
| `tr_settle_outbox_unresolved` | when the intent was made | one row, taken out when the intent is done. None for a settle that the edge answers | the drain's health, every second or two, and the page for an old backlog |
| `tr_lease_winners_by_work` | when a pack's work was done | a pack's row, moved once. A pack holds many requests | the sweep over packs that wait, a closed lease's retirement, and the comparison of records |

Two things are paid for that nobody uses:

- `tr_generation_by_terminal_at` keeps every payload a second time. It is as large
  as the table, for a check that reads 5,000 rows.
- Half of what is written to `tr_reservation_by_expiry` is for settled rows. No
  statement in the repository asks it for one.

Other indexes with a time in them are spread already, or get few rows:
`tr_settle_outbox_due_v2` and `tr_settle_followup_by_due` begin with a shard,
`tr_lease_by_retirement` has a row a lease, `spend_lease_open_due` one an open
lease of the older kind, and `tr_gateway_authorization_by_zero_reap` one a refund of
one kind.

**How the limit shows.** Spanner lists the busy splits in
`SPANNER_SYS.SPLIT_STATS_TOP_HOUR` and keeps thirty days of them. Each has a score,
of which 50 is warm and 100 is hot, the tables and indexes in it, and what keeps it
from being split. `MOVING_HOT_SPOT` there is this limit. In the thirty days before
2026-12-25 it listed one split, in seven hours of two days, below 50 and with nothing
that keeps it from being split. What one place takes before it is full has not been
measured for these rows. So this note gives no rate at which each change is due, only
the sign that it is.

## 2. The way out

The settle queue had this fault and was mended: `tr_settle_outbox_due_v2` took the
place of an index by status and time (`scripts/deploy/migrate_typed_counters.sh`,
`scripts/deploy/retire_settle_outbox_hot_index.sh`). A shard made from the row's own
key comes first and spreads the newest rows over 16 places:

```sql
MOD(MOD(FARM_FINGERPRINT(reservation_id), 16) + 16, 16)
```

The columns below need not be stored. Spanner lets an index have a computed column
in its key that is not stored, and adding one writes no row of the table. Only the
new index is filled from the rows that are there. The queue's own shard is a stored
one, which Spanner had to write into every row first.

A reader then asks each of the 16 places and puts the answers together. Two forms
were tried on the emulator with 400 rows, and both gave the rows of today's
statement in its order:

- A join with the shards, as `storage_gcp_settle_followups.py` has it. Short, but it
  reads every row that is due before it takes the first ones. It is right where few
  are due.
- A union of 16 reads, each with its own limit. It reads at most 16 times the limit,
  however many are due. The reaper needs this one: a backlog is what it is for.

Sixteen is the number that the repository uses for its queues. At 20,000 requests a
second it leaves 1,250 a second for each place. Whether that is few enough is for
the load plan's first stage to show. The number is part of the index, so another one
means another index, made in the same way.

## 3. Each index

**1. `tr_generation_by_terminal_at`** becomes `(end_shard, terminal_at DESC)` with
nothing stored. The delivery check takes its 5,000 rows' payloads from the table,
by key, twice an hour. This is the change that saves most: each generation then
writes its payload once and not twice, today as well as at a high rate.

**2. `tr_reservation_by_expiry`** becomes an index of open reservations alone, by
shard and expiry, with both columns empty once the row is settled, and null
filtered. The settle then takes a row out and writes none.

- `expires_at` can be empty, and today's index has such rows too, which
  `fastpathctl lease-id-backfill` walks first. The computed expiry of an open row
  without one is therefore the latest time there is, so that no open row is left
  out.
- The statements to change: the reaper's two and the leased scan's one
  (`storage_gcp_authorize.py`), the four of the backfill
  (`fastpath/internal/store/backfill.go`), the identity check's
  (`fastpath/internal/store/identity.go`), `scripts/consolidate_starter_credit.py`,
  and the runbook's query.
- The backfill's cursor goes on from an expiry and an id. Over 16 places it goes
  through them one after the other, and its cursor names the place too.

**3. `tr_reservation_by_terminal`.** Its one regular reader does not grow with the
load either: it reads two whole hours of reservations, once an hour. At 5,000 a second
that is 36 million rows a run. A shard would mend the writes and leave that. The
rollup compares what a settle cost with what was held for it. If the settle's event
to ClickHouse carried the hold, the rollup would be a query there, and this index
could go. Its event does not carry it today. So the order is: the event first, then
the rollup, then the runbook's query, then the index goes and none takes its place.

**4. `tr_settle_outbox_unresolved`** becomes `(queue_shard, unresolved_at)` with the
same two columns stored. The shard is there already. Its readers want the oldest
first, up to a limit, or a span of time, so they take the union. Settles that the
edge answers leave no intent (step 11 of `fast-admission-terminals.md`, section 8),
so once that step is at all of them this index gets far fewer rows. It is looked at
again then.

**5. `tr_lease_winners_by_work`** comes last. It has the fewest writes, and only its
finished half is in one place: packs that wait all have an empty time and lie by
workspace. It also carries a lock. A closed lease's retirement and the markers of
its packs contend for one range of this index (`lockPendingPacks` in
`fastpath/internal/store/close.go`), and models and code guards in `proofs/` speak of
it. The way out would be two indexes: one of the packs that wait, by lease, which
keeps that range as it is, and one of the finished ones by shard and time for the
comparison. That needs the models to be read again and a full review.

## 4. The order of one change

1. The columns and the new index are added by the script that made the old one, and
   the deploy waits until the index can be read (`wait_index_read_write`). No running
   code reads it. From here on both indexes are written.
2. The readers move to the new index. A test on the emulator holds the old and the
   new statement to the same rows in the same order, with equal times, empty times
   and more rows than the limit in one shard. The emulator reads a null filtered
   index on such columns only with a hint of its own, so the plan of each statement is
   looked at in production too, before the readers move.
3. The old index is dropped by a script of its own, once nothing that can still run
   names it. A statement that names an index that is gone fails. That is every
   serving revision, the one a deploy would go back to, every pinned node release
   and its tools, and the jobs on the ClickHouse nodes.

The way back is the release before, up to step 3. After it the old index has to be
made again, which takes as long as the filling did.

At most one of these is under way at a time, and none while a size of a step is
being counted, since the filling uses the database's processors and would show in the
latencies that are read there.

## 5. What is proposed

- **Now, nothing.** The rollout goes first.
- **After step 12, the first and the second.** They pay for themselves at any load:
  less is written and less is kept. They also take away the two busiest of the five
  places.
- **The third's event** can be added with any change of that event.
- **The fourth** is looked at once the edge answers every settle.
- **The fifth**, and a larger number of shards, wait for the sign of section 1. A
  daily look at that list costs one small read, and a `MOVING_HOT_SPOT` in it can
  page.

Each asks for a yes of its own before its first statement is run.
