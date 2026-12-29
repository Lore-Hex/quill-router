# The indexes that are ordered by time

Status: the first index is changed. `scripts/deploy/migrate_generation_records.sh` makes
`tr_generation_by_end`, `clickhouse/verify_spanner_delivery.py` reads it, and
`scripts/deploy/retire_generation_time_index.sh` drops `tr_generation_by_terminal_at` at
the end of a deploy, once Spanner's counts show no read of it for some hours. The second
index is under way, at step 1 of section 4: `scripts/deploy/migrate_typed_counters.sh`
adds `open_shard` and `open_expires_at`, makes `tr_reservation_open_by_expiry`, and
waits for it. Nothing reads it yet, and `tr_reservation_by_expiry` is still written.
Sections 1 and 3 say how it was before. The remaining three are not built, and today's
load needs none of them. Each change below is one to production's schema and is asked for
by itself. The limit is described in `fast-admission-load-20000.md`, section 2.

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
| `tr_reservation_by_expiry` | settled, expiry | one row at the authorize, moved by each heartbeat that puts the expiry off. The settle takes it out and writes another | the reaper, the scan for expired leased requests, the counts of open holds, and tools, all for `settled = false` (section 3) |
| `tr_reservation_by_terminal` | settled, the end, with two amounts and the hold's kind | one row | the overrun rollup, once an hour, the last two hours whole (`clickhouse/rollup_reservation_overruns.py`), the count of a backfill (`scripts/backfill_reservation_terminal_at.py`), and the query for a burst of reaps in `docs/runbook.md` |
| `tr_settle_outbox_unresolved` | when the intent was made | one row for a settle that is written down first and booked after, taken out when it is booked. None for a marked settle, whoever answers it, and none for one that is booked in the commit that writes it | the drain's health, every second or two, the shadow's observation, and queries in `docs/runbook.md` and `docs/runbooks/region-out.md` |
| `tr_lease_winners_by_work` | when a pack's work was done | a pack's row, moved once. A pack holds many requests | the sweep over packs that wait, a closed lease's retirement, the comparison of records, and queries in `docs/runbooks/fastpath-deploy.md` and `docs/runbooks/fastpath-key-rotation.md` |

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

**1. `tr_generation_by_terminal_at`** becomes `tr_generation_by_end` on
`(end_shard, terminal_at DESC)` with nothing stored. The delivery check takes
its 5,000 rows' payloads from the table, by key, twice an hour. This is the
change that saves most: each generation then writes its payload once and not
twice, today as well as at a high rate. It does so from step 4 on, once every
ClickHouse node's delivery check reads the new index.

**2. `tr_reservation_by_expiry`** becomes `tr_reservation_open_by_expiry`, a null
filtered index of open reservations alone on `(open_shard, open_expires_at)` with
nothing stored, both computed columns empty once the row is settled. The settle then
takes a row out and writes none (from step 4 on, once the old index is dropped).

- `expires_at` can be empty, and today's index has such rows too, which
  `fastpathctl lease-id-backfill` walks first. The computed expiry of an open row
  without one is therefore the latest time there is, so that no open row is left
  out.
- Those that name the index: the reaper's two and the leased scan's one
  (`storage_gcp_authorize.py`), the four of the backfill
  (`fastpath/internal/store/backfill.go`), the identity check's
  (`fastpath/internal/store/identity.go`), `scripts/consolidate_starter_credit.py`,
  and the queries in `docs/runbook.md` and `fast-admission-messages.md`.
- **Those that do not name it, and need it all the same.** They ask for
  `settled = false` of a workspace, a key or everyone, and this is the one index
  that spares them the whole table: the counts of open holds and the repairs in
  `storage_gcp_counter_reconcile.py`, which a check runs daily, the two reshards of a
  workspace's credit and of a key (`storage_gcp_credit_shard_admin.py`,
  `storage_gcp_key_shard_admin.py`), whose second count is inside the transaction
  that writes, `scripts/provision_fastpath_p1_workspace.py` and
  `scripts/backfill_reservation_terminal_at.py`. With the old index gone and nothing
  changed here, each would read thirty days of reservations, and a reshard would
  lock them. Each names the new index and says `open_shard IS NOT NULL` first. A test
  then refuses a statement on `tr_reservation` that asks for open rows by neither a
  key nor an index's name.
- The backfill's cursor goes on from an expiry and an id. Over 16 places it goes
  through them one after the other, and its cursor names the place too.

**3. `tr_reservation_by_terminal`** becomes `(end_shard, terminal_at)` with the same
three columns stored, null filtered as now. The rollup and the count want sums and
no order, so the shards are simply all read. The runbook's query joins the same way.

That mends the writes and leaves another limit: the rollup reads two whole hours of
reservations, once an hour, which at 5,000 a second is 36 million rows a run. To
do without the index is no way out as things are. What ClickHouse has of a settle
does not carry its hold or its end. A refund and a reap send it nothing, and the
rollup counts both, by the hour of the end. The runbook looks for the reaps
themselves. So the rollup's own work is a question for the rollup, to be answered
before that rate and apart from this one.

**4. `tr_settle_outbox_unresolved`** becomes `(queue_shard, unresolved_at)` with the
same two columns stored. The shard is there already. Its readers want the oldest
first, up to a limit, or a span of time, so they take the union.
`storage_gcp_shadow_observation.py` holds the same statement a second time and
refuses any other, so both change together. Marked settles write nothing here
already, so step 11 of `fast-admission-terminals.md` takes nothing off it. What
writes here are settles without a mark: those that the asynchronous wire accepts
and the drain books, leased requests that are not streams, which no step marks yet,
and settles whose one commit did not go through.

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
   the deploy waits until the index can be read, as `migrate_typed_counters.sh` does
   (`wait_index_read_write`; one of the scripts has no such wait yet). No running
   code reads it. From here on both indexes are written.
2. The readers move to the new index. A test on the emulator holds the old and the
   new statement to the same rows in the same order, with equal times, empty times
   and more rows than the limit in one shard. The emulator reads a null filtered
   index on such columns only with a hint of its own, so the plan of each statement is
   looked at in production too, before the readers move. A reader that asks for ranges of
   keys, as the first index's does, has no plan. It is tried once in production instead.
3. The script of step 1 stops making the old index, and waiting for it. Every deploy
   runs those scripts, and each makes what it does not find: an index that was
   dropped first would be made and filled again by the next deploy. The expected
   schema (`tests/conformance/spanner_ddl.py`, `fastpath/schema/fastpath.sql`) loses
   it in the same change, and the nightly comparison with production is told of the
   one index that is still there.
4. The old index is dropped by a script of its own, once that change runs in every
   region and nothing that can still run names the index. A statement that names an
   index that is gone fails, and one that needed it unnamed reads the whole table.
   That is every serving revision, the one a deploy would go back to, the settle
   drain, which is a service of its own and is deployed last, every pinned node
   release and its tools, the jobs on the ClickHouse nodes, and the runbooks.

The way back is the release before, up to step 4. After it the old index has to be
made again, which takes as long as the filling did.

At most one of these is under way at a time, and none while a size of a step is
being counted, since the filling uses the database's processors and would show in the
latencies that are read there.

## 5. What is proposed

- **Now, nothing.** The rollout goes first.
- **After step 12, the first and the second.** They pay for themselves at any load:
  less is written and less is kept. They also take away the two busiest of the five
  places.
- **The third, the fourth and the fifth**, and a larger number of shards, wait for the
  sign of section 1. A daily look at that list costs one small read, and a
  `MOVING_HOT_SPOT` in it can page.

Each asks for a yes of its own before its first statement is run.
