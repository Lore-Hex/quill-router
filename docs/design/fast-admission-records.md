# Per-request rows in the main database

Status: **step 1 (section 3) is approved and built; the rest is a design, for the operator
to decide.** It proposes two small steps, and says what the larger one, no row at all, has to
settle first. That one is stage C of
[`fast-admission-terminals.md`](fast-admission-terminals.md) section 6 and gets a design of
its own. The main design is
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
| the analytics outboxes, the staged record, its share of a pack | about 1 KB | until drained, or 7 days after the lease retires | |

That is about 20 KB. (A settle that Python answers by the settle outbox leaves a row there
too. Its body is cleared when it is done, and the rest stays 30 days.) At the target of
[`fast-admission-load-20000.md`](fast-admission-load-20000.md), 20,000 requests a second on
average, it is some 52 billion requests and 1,000 TB a month. Two things in the table are
plain waste:

- **`tr_lease_record` holds a full record twice.** For each settle, and for each request that
  the reaper ends, the auditor writes a `generation` row and an `activity` row with the same
  body (`fastpath/internal/auditor/pending.go`, `record`). Whoever reads one reads the
  `generation` row (`store.ReadLeaseRecords`), or takes it first where both are there
  (`store.WrittenDisposition`).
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
| A workspace's usage, held to the requests behind it. This holds for requests without a lease: a leased one's reservation says zero, and its charge is counted by the lease | `storage_gcp_counter_reconcile.py` |

What they need is the row, its keys and its small columns. The large columns are read in the
first minutes and then almost never.

## 3. Step 1: nothing twice, nothing for good

1. The auditor writes one row for a settle or a reap to `tr_lease_record`, the `generation`
   row, and no `activity` row. `store.WrittenDisposition` keeps reading an `activity` row
   that stands alone.
2. `tr_lease_record` gets a column `written_at` and a policy that deletes a row 30 days after
   it. That is as long as the authorization beside it answers how the request ended. The
   column has the time of the write as its default, and it is added with that default. So
   Spanner dates each new row, of whatever release the node is, and as it adds the column it
   dates the rows that are there. No node has to know of the column, and no script goes
   over the old rows. (`tr_lease.granted_at` was added without a default, and given one
   after, so that the leases of before have no time. Here every row is to have one.)

A pack can wait for one settle's late record while its others are done. After 30 days of that
the others' rows are gone when it ends, and the comparer says `record_missing` of them. It
would have nothing to compare them with either: their authorizations, reservations and
generations go 30 days after their end too, and it says `row_missing` for those today (`short`
for a record that is a short one, which it does not compare). No money hangs on it, and
`pending_work_overdue` is raised in each hour of those 30 days. So nothing is built for it.

The payload in `tr_generation_by_terminal_at` is a third thing held twice. It is not part of
this step: that index goes with the change that is under way
([`fast-admission-time-ordered-indexes.md`](fast-admission-time-ordered-indexes.md)).

- *Order:* none between the two. The column and the policy come with a deploy of the
  routers, by `migrate_fastpath.sh`; the single row comes with a node release. To date the
  rows that are there takes Spanner a while, in the background, as an index does. So that
  deploy is not made while a size of a step is being counted.
- *Gate:* a full day on the new release is closed off as the runbook has it ("Closing off a
  day, or a size"), so that every pack of the day has its records. The comparer reads
  neither the new column nor whether a second row is there, and it counts reaps, refunds and
  releases without reading their records. So two more things are looked at:
  - Fresh winners of each kind, taken from their packs and read by primary key, with the
    authorization ID that the lease has. A settle and a reap have one `generation` row and
    nothing else, a refund and a release that was asked for have one `disposition` row, and
    each has its time. A request that a closing lease released by itself is in no pack and
    has no row, which is right. A few winners of days before the column have a time too.
  - In the schema, the policy as written.
- *Way back:* for the single row, the release before. It writes both rows again, and nothing
  has missed the second. The column and the policy stay on, and a deleted row does not come
  back.

It takes a request from about 20 KB to about 16.5, and one write away from each settle.

## 4. Step 2: old bodies on the cheap disks

Spanner can keep a column on solid-state disks while it is new and move it to hard disks
once it is old ([tiered storage](https://docs.cloud.google.com/spanner/docs/tiered-storage),
in the edition that we have). Hard disks cost a fifth. The row, its keys, its indexes and
its small columns stay where they are, every reader stays as it is, and moving costs
nothing. So:

- one locality group, `old_bodies`: solid-state for 3 days, then hard disk;
- in it these columns and no others: `tr_lease_record.body`, `tr_generation.payload`,
  `tr_gateway_authorization.payload` and `.pricing_snapshot`.

The tables stay in the default group, so whether a row exists is still known without the
slow disks. That matters for each insert, and for the unique retry key.

What changes: Spanner moves a body between 3 and 10 days after it was written, and from then
on it is read from a hard disk, some 1,000 reads a second for each node and region.

- Most of section 2's readers ask for one old body by its key, and seldom.
- The two payout scripts, run by hand, are the exception. They ask for every settled
  authorization since a date, 48 hours back unless told otherwise. No index has that date, so
  they go through the whole table and carry each payload of those hours, whoever is to be
  paid. At the target 48 hours are 3.5 billion requests. That cannot run on the serving
  database, with this step or without it. So before this step they get a way to their rows
  that is no scan, and both the 48 hours and a longer recovery are measured on a separate
  database of a real shape, on both kinds of disk.
- Two rare repairs write an old body again: that of an activity, and a settle that comes
  after its request was closed at zero. The new body goes to the fast disks and moves again
  later.

- *Order:* `tr_lease_record` first, since no customer waits for it, then `tr_generation`,
  then the authorizations, a week apart.
- *Gate for each:* the authorize's and the settle's times are as before. A settle reads the
  large columns with the small ones and writes to both in one transaction, and a column in a
  group of its own is a second place to do that in, on the fast disks too.
  `instance/disk_load` stays low. **And the auditor is not later than before:** it writes the
  generation and the lease's records after the customer has the answer, so none of those times
  shows it when it falls behind, and customers would see their activity, their keys' usage
  and their limits late. The time from a settle's publish to its pack's `work_done_at` stays
  within what [`fast-admission-terminals.md`](fast-admission-terminals.md) asks (section
  4.6): 99% under 30 seconds, none past two minutes. The runbook's close-off measures it.
- *Way back:* the columns go back to their table's own group, by an `ALTER COLUMN` that names
  the `default` one, which Spanner carries out within about a week. Then all the times of the
  gate are looked at again, the auditor's too. To set the group's storage to solid-state helps
  only where the hard disks are what is slow: the second place stays.
- *When:* once the database passes 1 TiB. Below that it saves less than about $250 a month.

## 5. What it costs

A month of 52 billion requests held for 30 days, before discounts. Spanner's prices are
those of the multi-region table for North America in Enterprise Plus: $3.705 a node-hour,
about $0.52 a GiB-month on solid-state and $0.104 on hard disk. A node holds 10 TiB of both
together, and the autoscaler keeps a twentieth of it free, so it would ask for 100 where the
table says 95. (Its ceiling is ten nodes today.) Bodies are taken to leave the fast disks after
10 days, the slowest.

| | Bytes a request | Storage a month | Nodes only to hold it | Those nodes a month |
|---|---|---|---|---|
| Today's rows | about 20 KB | about $502,000 | 95 | $257,000 |
| After step 1 | about 16.5 KB | about $414,000 | 78 | $211,000 |
| And without the old index by time | about 14.5 KB | about $364,000 | 69 | $187,000 |
| And after step 2 | the same, 6.2 KB of it on hard disks | about $240,000 | 69 | $187,000 |
| No row for most requests (section 6) | under 1 KB | under $26,000 | 5 | $14,000 |

Each 100 bytes that a request leaves for 30 days cost about $2,500 a month at that size.
The month's size goes with the requests, so half of them cost half.

The writes come on top. A run of 1,000 requests a second without any row at the start used
about 15 points of one node
([`fast-admission-p1-results.md`](fast-admission-p1-results.md)), which makes seven to ten
nodes at the target. With today's rows it has not been measured and is several times that. A
node both holds and computes, so the larger of the two counts.

**So the small steps halve the storage at best and leave the nodes, and only section 6
reaches the target at a sane price.** At today's volume all of it is small money. Step 1 is
worth doing now since the table grows for good. The rest follows the load.

## 6. What a design without rows has to settle

Stage C begins after stage B has answered for 30 days, so in late January 2027. The way it
would go: the record topic, which carries each settle's full record already, feeds
ClickHouse, which answers what the rows answer; and a request that rides a lease gets no row
at its start. The reviews of this note found what such a design may not pass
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
   candidates, the terms. The gateway makes a key for a client that sent none, and only
   Python can tell the two apart today: by the signed boot, by what that boot declared and by
   the key's shape (`idempotency_key_source` in `routes/internal/gateway.py`). Go leaves the
   mark out of what it reads (`gwauth/request.go`). Both have to decide alike, and whatever
   is not surely the gateway's own keeps its row. The shape alone proves nothing.
6. **Usage of a key counted once.** A mark for each winner, written in the same transaction
   as the key's usage and the follow-up work, takes the place of the claim.
7. **ClickHouse has all that section 2 asks for:** the authorization's ID, the payee, the
   trace and the owner of the key, for refunds and releases as well. Those have no
   generation, and a late settle after a zero reap has one that costs nothing. A comparison
   counts each kind by itself. **It is also late.** The status of a settlement and the
   gateway's own recovery first look at the authorization to see who asks, and only then ask
   the lease (`routes/settlements.py`, `routes/internal/gateway.py`). Until ClickHouse has the
   request, something else must say whose it is. The two keep the answers they have, which
   differ: the status says "pending" to the owner and 404 to anyone else, and the recovery
   says `intent_durable` to the boot that admitted it, 401 to another and 404 where there is
   no such request. Once the lease has decided, both say so, also before ClickHouse does.
   The test holds the topic back while it asks, before the lease has decided and after.
8. **Something independent to compare with.** Once the auditor writes no generation, a row
   that ClickHouse lost must still be missed: by the packs while they are kept, and by the
   archive after.
9. **The archive stays the way back.** The record subscription keeps 31 days. The archive has
   no end, and the repair after a longer outage begins from it. If a price makes it end one
   day, then well after that repair could still need it.
10. **The record topic is money's path already.** A settle needs its record published before
    the owner sees it. A request that does not stream, whose hold runs out while the topic is
    down, goes free.
11. **Old stagers lose what they do not know:** they acknowledge a kind of message that they
    cannot read. So the readers go first there too.
12. **ClickHouse's first hole**, that one host does all the writing
    ([`clickhouse-high-availability.md`](clickhouse-high-availability.md), G1), is closed.
13. **A request that nobody wrote down.** An owner can admit a request, hold its money in
    memory and stop before it logs anything. Its lease then closes, and gives the money back.
    Today the open row still shows that the request was there, and the reaper ends it. Without
    the row neither a pack nor the archive names it. The count of open rows by which an old
    envelope key is retired (`store/census.go`) needs another source too.
14. **A generation that the topic never had.** An unmarked settle whose full record is over
    2 MiB, or cannot be written, sends a short one, and Python writes the rest. A marked one
    is refused instead: 503, nothing sent, and the lease has charged nothing, so the gateway
    tries again (`fastpath_settle.marked_record`). Without a row that refusal must stay.
    Nobody may expect Python to mend such a settle later. And a settle that comes after its
    request was closed at zero writes its free generation itself, with no message. That one
    needs a lasting source of its own, and a check that it arrived.

What takes the rows' place for the same month: Pub/Sub, about $37,000 for 6 KB a request
published, read once and archived ($40, $40 and $50 a TiB); Cloud Storage, about $6,000 a
month for each month of the archive that is kept; and ClickHouse, not measured yet.

**The other ways.** Bigtable would take the same rows with the same readers, at a third of
the storage price. But no transaction spans it and Spanner, so points 5 and 6 would stay in
Spanner anyway, and it is one more database to run. More Spanner nodes need nothing built
and cost what section 5 says.

## 7. For the operator to decide

1. **Step 1** was approved on 2026-12-28. One table gets an age limit of 30 days, and one
   duplicate is no longer written. No customer sees either.
2. **Step 2 once the database passes 1 TiB?** The large columns of old requests go to
   slower disks of the same database. Nothing is deleted sooner.
3. **Section 6 comes back** with its own design in late January.
