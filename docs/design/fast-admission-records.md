# Per-request rows out of the main database

Status: **a design, for the operator to decide.** Nothing of it is built and nothing
moves before that. It answers the questions that
[`fast-admission-terminals.md`](fast-admission-terminals.md) section 6 leaves to "a
separate design", and settles decision 3 there ("Spanner in batches now, ClickHouse
later"). The main design is
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
(section 4.9 has the records and lookups). It wins where this says nothing.

Sizes were measured in production on 2026-12-27. Prices are Google's list prices of the
same day (section 6).

## 1. The limit

The fast path decides money by lease. A lease is a handful of rows, however many requests
it carries. Yet each request still leaves its own rows in Spanner:

| Row | Size, with its indexes | Kept | What it is for |
|---|---|---|---|
| `tr_gateway_authorization` | about 7 KB | 30 days after the end | the admission's facts, and today's claim of the one settle |
| `tr_reservation` | under 1 KB | 30 days after the end | the hold, and the reaper's order |
| `tr_generation` | about 2 KB, and 2 KB more in its index by time | 30 days | what the customer sees of a request |
| `tr_lease_record`, two rows | about 7 KB | **for good** | the full record twice, for the comparison of step 7; and how a request ended, once its pack is gone |
| `tr_lease_staged` | about 5 KB, for seconds | until its winner is recorded | the full record on its way |
| the two analytics outboxes | about 1 KB | 7 and 30 days at most | the way to ClickHouse |
| its share of a pack, `tr_lease_winners` | under 1 KB | 7 days after its lease closes | **who won, and for how much** |

Only the last row decides anything about money. The rest are copies and lookups.

At the target of [`fast-admission-load-20000.md`](fast-admission-load-20000.md), say
10,000 requests a second on average and 20,000 at the peak, that is some 26 billion
requests a month and about 500 TB in Spanner. It costs more to store than all the rest of
the fast path costs to run (section 6), and Spanner would need some 48 nodes only to hold
it, before a single write. Each row is also a write at the start, one at the end and a
delete 30 days later.

`tr_lease_record` is worth a line of its own: it has no row deletion policy, and nothing
in the repository deletes from it. It grows today.

## 2. What stays in Spanner

- Balances, key limits and their windows, leases, donors, packs of winners, the drain log.
- One row for each request that sends a retry key of the client's own (decision 5).
- Every row of a request that does not ride a lease: Python's path, on all clouds, is not
  changed by this design. Its rows go on as they are, only shorter (step 2).

## 3. Where each fact goes

| Fact | Today | After |
|---|---|---|
| Who won, the charge | the pack | the pack, unchanged |
| Prices, candidates, fee terms, key, workspace, region, boot | the authorization row | the ticket and price snapshot, which the gateway already gets at admission and gives back with an `async-v1` settle |
| The same, for a stream that never settles | the authorization row | its first heartbeat's record, on the lease's log (4.9) |
| The full record of a settle | `tr_lease_staged`, then three tables | the record topic, then ClickHouse. Cloud Storage has every message too |
| What `GET /generation` and the activity page show | `tr_generation`; ClickHouse | ClickHouse |
| Refunds and releases | rows and `tr_lease_record` | a disposition row in ClickHouse |
| How a request ended, asked by the gateway | the authorization row | the pack while it is kept, then ClickHouse, else `pending` |

## 4. The ways weighed

**A. Keep the rows, but not twice and not long.** No new store and no new reader. It takes
storage down to about a quarter and no write at the start or end away. It is worth doing
at once, whatever else is decided.

**B. No row, records in ClickHouse.** Takes away the storage and the writes. It needs no
new system: the record topic, the stager, the archive in Cloud Storage and ClickHouse with
its three replicas are all running. The price is that every reader of a row has to be moved
or shown not to need one.

**C. The same rows in Bigtable.** The rows' readers would hardly change, and a key lookup
there is quick. But it is one more database to run, copy and secure, and no transaction
spans it and Spanner, so each crash between the two needs its own repair. It would cost
more than B and buy only the lookups, which the pack and ClickHouse answer.

**D. More Spanner nodes.** Nothing to build. It costs the most by far, and the cost grows
with each request.

**Proposed: A now, then B in the order of section 5.** C stays the way out if a lookup
turns out to need an answer that ClickHouse cannot give in time.

## 5. The steps

Each stands alone, is off until its gate is met, and has a way back that needs no data to
be moved.

**Step 1: nothing twice.**
- For a settle whose real rows the auditor writes itself, it writes one small row to
  `tr_lease_record` and not two with the whole record: the outcome, the cost, the digest
  and the boot. That is all that is asked of it once the pack is gone.
- What reads the whole record there today is moved first: the count of records without all
  their fields (`close_off.py windows`) is taken when the auditor has the staged record in
  hand. The settles that Python books, the hundredth that is held back included, keep
  their whole record for the comparison.
- `tr_lease_record` gets a time and a row deletion policy of 30 days, like its neighbours.
  Its rows of before have no time and are deleted by a script, in small bounded batches by
  key.
- `tr_generation_by_terminal_at`, which holds the payload a second time, is dropped at the
  end of the change that is under way
  ([`fast-admission-time-ordered-indexes.md`](fast-admission-time-ordered-indexes.md)).
- *Gate:* the record comparison shows no difference in the four hours before.
- *Way back:* the switch. The archive in Cloud Storage has the whole record of the time
  between.

**Step 2: nothing long.**
- Ended authorizations and reservations are kept 8 days, not 30. Eight outlasts the
  gateway's retry queue and the seven days for which a pack is kept.
- First each reader of section 7 is shown not to ask for an older one, by a count of the
  age of what it reads over a week. A reader that does is moved to ClickHouse first.
- *Way back:* the policy's old number. What is deleted stays deleted, which is why the
  week's count comes first.

**Step 3: records in ClickHouse first.**
- The stager writes the full record and the outcome to ClickHouse as well. A job compares
  them with `tr_generation`, each hour, by lease: as many winners in the packs as rows
  there, and field by field for a hundredth.
- After 30 days without a difference, the readers move, one at a time: the activity
  page's single lookup, `GET /generation`, broadcasts, payouts.
- Last, the auditor stops writing `tr_generation` and the two outboxes for leased
  requests. The staged row stays until the pack's work is done, since it is what lets the
  auditor join a winner with its record without waiting for ClickHouse.
- *Gate:* the comparison; and ClickHouse's first hole closed, that one host does all the
  writing ([`clickhouse-high-availability.md`](clickhouse-high-availability.md), G1).
- *Way back:* the auditor writes the rows again. Those of the time between are filled from
  the archive in Cloud Storage.

**Step 4: no row at the start.** This is stage C. It begins after stage B has answered for
30 days (late January 2027), and has a spec and a model of its own. Section 6 of the
terminals design asks:

- *One authorization ID, and how an end finds its lease.* The owner makes the ID and the
  lease's ID is in it. That is so today for every leased request. The ticket binds it to
  the request, its boot and its prices.
- *What keeps a request from being charged twice.* The lease: the first end in its order
  wins, by the owner's sequence and then the drain log (4.5). Since stage A the row's claim
  only guards the rows.
- *Where the admission's facts live.* Section 3.
- *Every reader.* Section 7.
- *Requests that end up on Python anyway.* Python finds no row, reads the lease's ID in the
  authorization's and asks a front door, as it does for a marked settle today. When none
  answers it says 503, which the gateway repeats, and never 404. An ID without a lease in
  it is one of Python's own and has its row.
- *Which retry keys are the client's.* A request that carries one keeps its one row, small:
  the key, the authorization's ID and the ticket's digest.
- *Who gets no row.* Only a request whose gateway gives its ticket back with every end,
  refunds too. Refunds do not carry it yet, so the gateway changes first.
- *Way back:* rows are written again from the next request on. Requests without one end by
  their ticket, whichever release answers.

**Step 5: smaller records.** The record topic takes one uncompressed message a request.
Sent in groups and compressed it is about a quarter. Not needed before the volume is.

## 6. What it costs

At 26 billion requests a month, a month of storage held, list prices, before discounts.
Spanner's are those of the multi-region table for North America in Enterprise Plus:
$3.705 a node-hour and about $0.52 a GiB-month. A node holds at most 10 TiB.

| | Bytes a request in Spanner | Storage a month | Nodes only to hold it |
|---|---|---|---|
| Today's rows | about 20 KB, 30 days | about $250,000 | 48, about $130,000 |
| After steps 1 and 2 | about 5 KB on average over 30 days | about $64,000 | 12 |
| After step 3 | about 2.5 KB | about $32,000 | 6 |
| After step 4 | under 1 KB for 8 days | about $2,000 to $4,000 | 1 |

What takes the rows' place, for the same month:

| | A month |
|---|---|
| Pub/Sub: 6 KB a request, published, read once and archived ($40, $40 and $50 a TiB) | about $18,000, a quarter of it after step 5. Mostly paid already for the settle log |
| Cloud Storage: the archive, kept 30 days, standard class | about $3,000 |
| ClickHouse: assumed 200 bytes a row on disk, three replicas | about $2,000 a month's data. **Not measured** |

What the writes cost is on top and is not in the first table. A run of 1,000 requests a
second without any row at the start used about 15 points of one node
([`fast-admission-p1-results.md`](fast-admission-p1-results.md)), which makes about ten
nodes at the target's peak, some $27,000 a month. With today's rows it has not been
measured, and is several times that.

At today's volume all of this is small money. The reason to begin now is that steps 1 to 3
take weeks of comparison that cannot be hurried when the load is there.

## 7. Every reader of the rows

| Reader | Asks for | After step 2 | After step 4, for a leased request |
|---|---|---|---|
| settle, refund, heartbeat | the authorization | the row | the ticket and the lease |
| settle outbox, follow-ups, refills | the authorization of a request that just ended | the row | the pack's winner and the staged record |
| the gateway's question how a request ended | the authorization, within its queue's life | the row | the pack, then ClickHouse, else `pending` |
| lookup by the gateway's request ID | the authorization by trace | the row | ClickHouse, else `pending` |
| replay of an authorize whose answer was lost | the row by its retry nonce | the row | the owner's memory. When the owner is gone the request is admitted anew, and the first hold is given back when it runs out. No charge |
| replay by the client's own key | the row by that key | the row | the small row |
| the reaper | reservations that ran out | the row | the owner for its open holds, the auditor for a lease that drains (4.8) |
| overrun rollup, open-hold counts | reservations by time | the rows | the leases' allocation, and ClickHouse |
| `GET /generation`, settlement status, broadcasts | the generation | the row | ClickHouse from step 3 on |
| payouts of app owners and custom models | authorization and generation | the rows; those of more than 8 days ago from ClickHouse | such keys do not ride leases |
| video and design jobs | the authorization, for the job's life | the row | not on leases |

## 8. When something fails

| What fails | What the customer sees | What is lost |
|---|---|---|
| ClickHouse is down | requests go on. `GET /generation` answers 503, as the activity page does | nothing: the record topic keeps messages for 31 days |
| The stager is down | the newest requests are missing from the activity page | nothing, as above |
| A row in ClickHouse is lost | a missing line in the activity | nothing: the hourly count by lease finds it, and it is written again from the archive |
| The record topic is down | settles fail and are repeated by the gateway; admission stops, as today | nothing |
| An owner dies between admission and the first record | the stream's first heartbeat fails, as today | the hold, until it runs out. No charge |
| A ticket is lost by the gateway | the settle is refused with 503 and repeated; at the end the hold runs out | the charge of that one request |

The last line is new: today the row stands in for a lost ticket. The gateway keeps both in
the same memory as the request itself, so what loses the one loses the other. The gate of
step 4 counts it for 30 days with the rows still there.

## 9. For the operator to decide

1. **Steps 1 and 2 now?** They are small changes to tables and to one writer, and need no
   new system. Step 2 deletes ended authorizations and reservations after 8 days, not 30.
2. **Step 3 as written:** ClickHouse as the only place of a leased request's record, with
   the archive behind it. Money stays in Spanner.
3. **How long the archive keeps a record.** 30 days covers a repair. A payment dispute can
   come after four months: keeping 400 days in the coldest class costs little and adds a
   place that holds customers' billing records for over a year.
4. **Step 4 is asked for again** with its own spec, after stage B's 30 days.
