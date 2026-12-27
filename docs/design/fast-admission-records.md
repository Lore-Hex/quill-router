# Per-request rows in the main database

Status: **a design, for the operator to decide.** Nothing of it is built. It proposes two
small steps, and says what the larger one, no row at all, has to settle first. That one is
stage C of [`fast-admission-terminals.md`](fast-admission-terminals.md) section 6 and gets
a design of its own. The main design is
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md),
which wins where this says nothing.

Sizes were measured in production on 2026-12-27. Prices are Google's list prices of the
same day.

## 1. The limit

The fast path decides money by lease. A lease is a handful of rows, however many requests
it carries. Yet each request still leaves its own rows in Spanner:

| Row | Size, with its indexes | Kept | Of it, the large columns |
|---|---|---|---|
| `tr_gateway_authorization` | about 7 KB | 30 days after the end | `payload`, `pricing_snapshot`: 3.8 KB |
| `tr_reservation` | about 1 KB | 30 days after the end | |
| `tr_generation` | about 4 KB | 30 days | `payload`: 2 KB, and once more in the index by time |
| `tr_lease_record` | about 7 KB | **for good** | `body`: 3.5 KB, in each of two rows |
| the outboxes, the staged record, its share of a pack | about 1 KB | until drained, or 7 days after the lease retires | |

That is about 20 KB. At the target of
[`fast-admission-load-20000.md`](fast-admission-load-20000.md), 10,000 requests a second on
average and 20,000 at the peak, it is some 26 billion requests and 500 TB a month. Two
things in the table are plain waste:

- **`tr_lease_record` holds a settle's full record twice.** The auditor writes a
  `generation` row and an `activity` row with the same body
  (`fastpath/internal/auditor/pending.go`, `record`). Whoever reads one reads the
  `generation` row (`store.ReadLeaseRecords`, `store.WrittenDisposition`).
- **Nothing deletes from it.** It has no row deletion policy, and no code removes a row.

## 2. Why the rows cannot simply go, or go sooner

Most of these rows guard something. An earlier draft of this note proposed to keep ended
authorizations and reservations for 8 days instead of 30. Its review showed what that would
break, so **the 30 days stay**:

| What rests on the row | Where |
|---|---|
| A client's own retry key is good for as long as its row. Once the row is gone, the same key is admitted and charged again | `tr_reservation`'s unique `idempotency_scope` |
| Compensation for a whole batch counts an item without a row as never authorized, and says that it relies on 28 days | `scripts/sealed_batch_compensation.py` |
| A key's usage is counted once: the auditor's claim of the row is in the same transaction. The lease guards the workspace's money alone | `fastpath/internal/store/settlewrite.go` |
| A customer's question about a request or a settlement, by its ID or its trace | `routes/activity.py`, `routes/settlements.py`, `routes/mcp.py` |
| Payouts to app owners and custom models, reconciled after the fact | `scripts/reconcile_app_markup_payouts.py`, `scripts/reconcile_custom_model_payouts.py` |
| A video job's cost, asked for after the job | `routes/internal/video_jobs.py` |
| A key's counters, held to the reservations behind them | `storage_gcp_counter_reconcile.py` |

What they need is the row, its keys and its small columns. The large columns are read in the
first minutes and then almost never.

## 3. Step 1: nothing twice, nothing for good

1. The auditor writes one row for a settle to `tr_lease_record`, the `generation` row, and
   no `activity` row.
2. `tr_lease_record` gets a column `written_at`, set as the row is written, and a policy that
   deletes a row 30 days after it. That is as long as the authorization beside it answers how
   the request ended. A row without the time is never deleted by the policy: the rows of
   before, and those that a node of an older release still writes. A script sets their time
   to now, in small batches by primary key, once no such node runs.
3. `tr_generation_by_terminal_at`, which holds the payload a second time, goes at the end of
   the change that is under way
   ([`fast-admission-time-ordered-indexes.md`](fast-admission-time-ordered-indexes.md)).

- *Order:* the column and the policy first, by `migrate_fastpath.sh`; then the node release
  that sets the column and leaves out the `activity` row; then the script.
- *Gate:* the record comparison (`compare.go`) goes on as it is, since it reads the
  `generation` row. It shows no difference for a day on the new release.
- *Way back:* the release before. It writes both rows again, and nothing has missed the
  second. A deleted row does not come back, which is why the policy has the age that the
  authorizations have had since they got one.

It takes a request from about 20 KB to about 15, and one write away from each settle.

## 4. Step 2: old bodies on the cheap disks

Spanner can keep a column on solid-state disks while it is new and move it to hard disks
once it is old ([tiered storage](https://docs.cloud.google.com/spanner/docs/tiered-storage),
in the edition that we have). Hard disks cost a fifth. The row, its keys, its indexes and
its small columns stay where they are, every reader stays as it is, and moving costs
nothing. So:

- one locality group, `old_bodies`: solid-state for 2 days, then hard disk;
- in it these columns and no others: `tr_lease_record.body`, `tr_generation.payload`,
  `tr_gateway_authorization.payload` and `.pricing_snapshot`.

The tables stay in the default group, so whether a row exists is still known without the
slow disks. That matters for each insert, and for the unique retry key.

What changes for a reader: a body that is more than two to nine days old takes a read from
a hard disk, some 1,000 a second for each node and region. What asks for one that old is
section 2's list, by key and seldom. A rewrite puts the body back on the fast disks, and a
row is last written when it settles.

- *Order:* `tr_lease_record` first, since no customer waits for it, then `tr_generation`,
  then the authorizations, a week apart.
- *Gate for each:* the authorize's and the settle's times are as before, since a body in a
  group of its own is a second place to read from, new or old. `instance/disk_load` stays
  low.
- *Way back:* the group's storage is set to solid-state, and Spanner moves the data back
  within about a week.
- *When:* once the database passes 1 TiB. Below that it saves less than $500 a month.

## 5. What it costs

A month of 26 billion requests held for 30 days, before discounts. Spanner's prices are
those of the multi-region table for North America in Enterprise Plus: $3.705 a node-hour,
about $0.52 a GiB-month on solid-state and $0.104 on hard disk. A node holds 10 TiB of both
together. Bodies are taken to leave the fast disks after 9 days, the slowest.

| | Bytes a request | Storage a month | Nodes only to hold it |
|---|---|---|---|
| Today's rows | about 20 KB | about $252,000 | 48 |
| After step 1 | about 15 KB | about $189,000 | 36 |
| After step 2 | the same, 6.5 KB of it on hard disks | about $123,000 | 36 |
| No row for most requests (section 6) | under 1 KB | under $13,000 | 3 |

Each 100 bytes that a request leaves for 30 days cost about $1,300 a month at that size.

The writes come on top. A run of 1,000 requests a second without any row at the start used
about 15 points of one node
([`fast-admission-p1-results.md`](fast-admission-p1-results.md)), which makes about ten
nodes at the target's peak. With today's rows it has not been measured and is several times
that. A node both holds and computes, so the larger of the two counts.

**So steps 1 and 2 halve the storage, and only section 6 ends it.** At today's volume all
of it is small money. Step 1 is worth doing now since the table grows for good. The rest
follows the load.

## 6. What a design without rows has to settle

Stage C begins after stage B has answered for 30 days, so in late January 2027. The way it
would go: the record topic, which carries each settle's full record already, feeds
ClickHouse, which answers what the rows answer; and a request that rides a lease gets no row
at its start. The review of this note's first draft found what such a design may not pass
over. Each needs an answer, with a test, before a row is left out:

1. **One ID.** Today the gateway holds one authorization ID and the owner makes another
   (`gwauth/ids.go`, `store/ids.go`). Only the owner's has the lease in it. A gateway's end
   without a row must find its lease.
2. **A signed envelope of the admission.** The ticket of today has the prices' hash, and not
   the boot, the hold, the owner, the tags or the model asked for. The main design's 4.4 has
   most of what it needs. The first heartbeat's record must carry the same, for a stream
   that never settles.
3. **It comes back with every end**, refunds and heartbeats too, on the older wire too, and
   it is kept when the gateway parks a settle for later. A parked one is repeated without
   an end, and a 404 buries it.
4. **Every release that can still serve reads it**, the one a rollback would bring back too,
   every node, the settle drain and the workers, before the first request without a row. An
   older router answers such a request with 404. Switching the rows on again does not help
   the requests that began without one.
5. **A client's own retry key** keeps one atomic row for its 30 days, whichever path admits
   the request. It has what a lost answer is made of again: the fingerprint, the nonce, the
   candidates, the terms.
6. **Usage of a key counted once.** A mark for each winner, written in the same transaction
   as the key's usage and the follow-up work, takes the place of the claim.
7. **ClickHouse has all that section 2 asks for:** the authorization's ID, the payee, the
   trace and the owner of the key, for refunds and releases as well. Those have no
   generation, and a late settle after a zero reap has one that costs nothing. A comparison
   counts each kind by itself.
8. **Something independent to compare with.** Once the auditor writes no generation, a row
   that ClickHouse lost must still be missed: by the packs while they are kept, and by the
   archive after.
9. **The archive outlasts the outage that it is there for.** The record subscription keeps
   31 days and the archive 30. A stager that is down for a month must still find both.
10. **The record topic is money's path already.** A settle needs its record published before
    the owner sees it. A request that does not stream, whose hold runs out while the topic is
    down, goes free.
11. **Old stagers lose what they do not know:** they acknowledge a kind of message that they
    cannot read. So the readers go first there too.
12. **ClickHouse's first hole**, that one host does all the writing
    ([`clickhouse-high-availability.md`](clickhouse-high-availability.md), G1), is closed.

What takes the rows' place for the same month: Pub/Sub, about $18,000 for 6 KB a request
published, read once and archived ($40, $40 and $50 a TiB); Cloud Storage, about $3,000 for
30 days of it; and ClickHouse, not measured yet.

**The other ways.** Bigtable would take the same rows with the same readers, at a third of
the storage price. But no transaction spans it and Spanner, so points 5 and 6 would stay in
Spanner anyway, and it is one more database to run. More Spanner nodes need nothing built
and cost what section 5 says.

## 7. For the operator to decide

1. **Step 1 now?** One table gets an age limit of 30 days, and one duplicate is no longer
   written. No customer sees either.
2. **Step 2 once the database passes 1 TiB?** The large columns of old requests go to
   slower disks of the same database. Nothing is deleted sooner.
3. **Section 6 comes back** with its own design in late January.
