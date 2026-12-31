# Terminals and records off the request path

Status: **plan, not built.** The operator made the decisions in §2 on
2026-12-09, and changed decision 11 on 2026-12-12. This is stage E4 of
[`fast-admission-enclave-direct.md`](fast-admission-enclave-direct.md), with
E3's heartbeats, cut into pull requests. It wins where they differ.

Code was read at quill-router `c9d6727e8` and quill-cloud-proxy `9e19ab91`
(prefixed `qcp:`). Every `qcp:` reference and every claim about the gateway
was checked again at quill-cloud-proxy `70352210`.

## 1. What this buys

A leased request is admitted without touching its customer's balance row. It
still costs Spanner, per request:

| Step | Today | Stage A | Stage B | Stage C |
|---|---|---|---|---|
| Authorize | one insert commit | same | same | none, unless the client sent a retry key |
| Stream heartbeat | one read-write transaction each | same | none | none |
| Settle | on the older wire, an intent commit and a records commit, with reads; a drained `async-v1` settle, an intent commit, the drain's claim, a records commit and a done-mark commit | reads | reads | none |
| Records and key usage | in the settle's commit | in the auditor's batches | same | same |

This is the usual path. A marked settle the lease cannot confirm writes no
intent or records and the gateway retries it (§4.2); with its owner out of
reach the front door still appends one drain-log row, as today. Refunds and
reaps cost what they cost today, until stage C.

- **Stage A: Python still answers, but stops writing.** The lease decides, the
  settle log keeps it, and the auditor writes the records.
- **Stage B: Go answers.** It reads the authorization's row to do it.
- **Stage C: no row.** It gets its own design first (§6).

The order is the safety. After stage A nothing about a settle lives in the
process that answered it, so in stage B Go or Python can answer any request,
in either order, and a switch can move between them at any time.

## 2. Decisions

1. **Price:** the charge uses the prices from when the request started.
2. **Durability:** a charge is safe once the gateway has its own copy and the
   billing log has confirmed it. The per-request database write goes only
   after the new way has run beside today's and matched it. A confirmed
   settle's records ride the record topic: its generation record and key
   usage are lost only if both the stager and the archive stay down for 31
   days, through both pages (§4.3). The charge itself stays in the lease's
   books.
3. **Records:** Spanner in batches now, ClickHouse later.
4. **Heartbeats:** no database write; Go keeps track.
5. **Client retry keys:** keep one database write, for those requests only.
6. **AWS and Azure:** stay on Python until Google is finished.
7. **Brand-new accounts:** stay on Python.
8. **Strictly capped keys:** stay on Python.
9. **`/v1/messages` streams:** they join without heartbeats, as requests that do
   not stream do (2026-12-29; before that, the gateway was to gain heartbeats
   for them).
10. **Regions:** one billing region per customer.
11. **Proof before scaling up:** synthetic first (2026-12-12: weeks, not
    months): the synthetic match of §8.1, then a day of real traffic at each
    gate and, since 2026-12-18, one for each size of a step that cuts over
    (§8). From step 11 on a window
    of the standing comparison takes the place of each day (§8.1). Until
    2026-12-12 it was real growth alone, a week at each, with a load test only
    before a customer who would triple our traffic.
12. **Our own monitoring traffic:** stays off Go. The workspace the gateway's
    rollout gate uses counts as ours.

Decisions 6, 7, 8, 10 and 12 keep what exists.

## 3. What the code does that the older documents do not say

- **Two settle wires.** On the older, the gateway posts usage and Python
  prices it. On `async-v1` it posts frozen prices with a signed ticket bound
  to them; Python checks them, the usage and the charge
  (`services/async_settle_handler.py`), and a `sync` mode of it finishes the
  settle before answering. A ticket lasts at most five minutes and some leased
  requests get none, so one request can use either wire, or both on a retry.
- **An `async-v1` settle is accepted in memory** in production: the 202 comes
  before anything is durable. Decision 2 is stricter.
- **The lease and the row use different authorization ids,** and the gateway
  never sees the lease's envelope. Only the row's payload links them.
- **The auditor writes credit balances and its own records.** Python writes
  the authorization, reservation, generation, activity, benchmark and
  key-usage rows.
- **A leased settle makes no auto-refill check** on the `combined` surface,
  which production runs, and no `async-v1` settle makes one on any surface. On
  `internal`, which cannot charge, the older wire's leased settle attaches the
  refill to its intent for the control plane's refill drain. On `async-v1` a
  settle sends no budget email and records no milestone. Step 7a fixes both
  before step 8: the refill check runs only once the settle's charge is
  booked, never after one that ended uncharged, and both the check and the
  claim count what open leases hold as unspent.
- **A leased settle sends no metadata broadcast and feeds no routing
  observation:** the older wire's route returns for it before both. No
  `async-v1` settle reports route fallbacks or provider funding. A mark
  changes nothing there: a leased settle sends no broadcast with one or without,
  until a change of its own sends them. The rest stays as it is.
- **The reaper refunds a leased row that has no heartbeat** when it expires,
  without asking the lease (`storage_gcp_authorize.py`).
- **A terminal the lease had already ended otherwise is left undecided**
  (`services/fastpath_settle.py`): on an open lease, any terminal after
  another kind won, except a settle or a refund after a reap of a stream's
  snapshot, which records the snapshot; on a closed one, a refund after a
  settle or after the auditor's zero reap of a hold no heartbeat reached. A
  closed lease's settle after a refund or a release, and its refund after a
  release, are decided. A release has no intent to record it, so a late
  terminal after one dies on an open lease and its rows stay open.
- **The lease's order puts the owner's records before the drain log's**
  (`terminalorder`), but not every drain-log row waits for the drain. A live
  owner, at each renewal round, adopts the rows committed since its last read
  (`adoptDrain`, `fastpath/internal/owner/spanner.go:143`): a row of a hold
  still open becomes the owner's own decision, and a later terminal finds the
  hold decided (`fastpath/internal/owner/adopt.go:315`, `adopt_test.go:164`). A
  row of a hold already decided changes nothing. Only a row no owner adopted is
  applied once the lease drains, behind the owner's records. So a terminal
  appended while its owner could not be reached loses to one the owner decides
  before its next renewal round reads the row, and wins over one it decides
  after.
- **The lease's read-only disposition asks no owner**
  (`FrontDoor.Disposition`): a winner the auditor has not stored yet reads as
  pending. A hold its owner admitted and never logged, because it crashed
  before any heartbeat or terminal, has no winner and no record: it reads as
  released only from its closed lease's row, which becomes eligible for
  deletion seven days after the lease retires
  (`fastpath/schema/fastpath.sql:269`), is gone typically within about 72
  hours more, and reads as pending after.
- **An envelope names no key**, so which rows a key sealed is known only by
  when they were admitted.
- **The reaper's scan is no census:** it skips a row with a pending or dead
  intent, stops at a limit, and loses for a while a row whose expiry it
  pushed out (`storage_gcp_authorize.py`).
- **A statement that stamps the commit time is its table's last write** in a
  transaction: Spanner refuses a later read or write of that table. Today's
  activity, benchmark and other outbox inserts stamp it, one settle per
  transaction.
- **Today's intent fixes an older-wire settle's facts** before its first
  answer: its drain rebuilds the generation from the intent alone, even once
  the endpoint has left the catalog (`_frozen_generation`). A settle the
  route prices again finds its endpoint and model in today's catalog or
  answers an error.
- **The `async-v1` frozen-price evaluator in Go is the gateway's.**
  `fastpath/` has only the routing snapshot's estimate, for admission.

## 4. Stage A: Python answers and stops writing

### 4.1 The mark

At admission a leased row is **marked**: its settle's records are the
auditor's to write. The edge and Python's own lease admission mark by the same
workspace list. A mark never changes, and a row without one is Python's, so
moving the list affects new requests only. A retried authorize finds the row
and its mark. Only a stream that froze its prices on its row is marked: a chat
or responses stream that Stage D let in, priced from its tokens. Stage D lets in
no messages stream yet (step 15). A request that does not stream freezes none
for this, so it is not marked, and Python writes its records as before. Those
follow once they freeze their prices too, which is step 17
(`fast-admission-not-streaming.md`). A few
other requests freeze prices for reasons of their own, speech, transcription and
fetch among them, and are not marked either: each has a way of its own to price
its settle, which that change is to take in. A stream with a receipt's fee is not
marked, since its frozen prices do not have the fee in them, and Python bills it
by the catalog. A video job never is marked: its reads and its 409 read the row's
settle at once. The mark is in the row's payload too, so a row says it twice, and is
the auditor's if either place does. The readers refuse a row whose two places
differ (§4.2), and the auditor keeps its winner for a person: with the one place, a
row that lost its mark would read as an unmarked one, and Python would write it
for the body of whichever settle came last. The payload of a row with no mark is as
it was. The column is plain and nullable, `lease_mark`, with a null-filtered
index, `tr_gateway_authorization_by_mark`, on `(lease_mark, settled)`, so open
marked rows are counted by a seek on a mark's value and `settled = false`, one
seek for each value a mark may have, and no writer can forget to clear
anything: the entry moves in whatever transaction sets `settled`. No column is
derived from the mark. The authorization table has a row for every request
the gateway authorizes, and a stored generated column would rewrite every one
of them, which the repository keeps out of a
routine deploy (`scripts/deploy/migrate_entity_ttl.sh`,
`tests/test_heavy_spanner_ddl_safety.py`); a new nullable column writes no
row, and a null-filtered index over rows that all read NULL in it writes no
entry. The mark's value names every mark the row has,
so step 12's second mark (§5.2) needs no schema change. Step 6 adds the
column and the index in the script that owns the authorization table
(`migrate_fastpath.sh` and its test leave that table out), run by hand before
the change merges, since a change under `scripts/deploy/` starts a rollout,
which migrates, and waited to be ready. The edge's read-back of a retried
authorize (`store.isOurs`) compares the new column too, so a row it wrote
never reads as another's.

Every leased row, marked or not, also keeps its lease's id, `lease_id`,
written once at admission by the edge and by Python and never cleared. It is
a plain nullable column too, for the same reason, with one null-filtered
index, `tr_gateway_authorization_by_lease`, on `(lease_id, settled)`, storing
`created_at`. A row's entry moves from its lease's open entries to its
settled ones in whatever transaction sets `settled`, so no writer clears
anything, and a row with no lease has no entry. Two questions are asked of
it:

- "No open row names this lease" is `SELECT 1 FROM tr_gateway_authorization
  @{FORCE_INDEX=tr_gateway_authorization_by_lease} WHERE lease_id = @lease
  AND settled = false LIMIT 1` returning nothing.
- "No open leased row was admitted before T" is a census, a lease at a
  time, and it has two askers: the key rotation runbook, whose T is when
  the key last sealed, and step 4's wait for older streams, whose T is when
  every router revision sent the new fields. It is asked at least an hour
  after T, and of the cutoff, T and a minute: a row's `created_at` is its
  admitting process's clock, read before the admission, so a row admitted
  before T reads no later than T and that clock's error.
  1. One read-only transaction lists every lease not yet retired, by the
     lease table's index on `(state, retire_at)` (below), a state at a
     time. One transaction is one time: read each at its own time, a lease
     that closed between two of the reads would be in neither.
  2. For each lease listed, one read-write transaction reads the lease's
     row. A lease retired since has no open row and takes no insert
     (below). For any other it raises the lease's floor, `admit_floor`, to
     the cutoff, and asks `SELECT 1 FROM tr_gateway_authorization
     @{FORCE_INDEX=tr_gateway_authorization_by_lease} WHERE lease_id =
     @lease AND settled = false AND created_at < @cutoff LIMIT 1`, which
     reads that lease's open entries and no row, every one of them when
     the answer is none.
  3. The census passes when no lease's seek found a row. One that found
     one is asked again later; the floors stay, and only rise.

  A leased insert reads its lease's floor with its retirement (below) and
  writes no row whose `created_at` is before the floor. The transaction in
  step 2 writes that cell and looks, so Spanner's serializable transactions
  order it against every insert under that lease: one that commits first is
  a row the seek finds, and one that commits after reads the floor and
  writes nothing older. So a paused admission that reaches its insert after
  the census, as one may (below), does not add a row the census did not
  count. Nothing else needs the floor, and a lease has none until a census
  sets it.

  The leases listed hold every row the askers mean. A lease is retired only
  when no open row names it, a leased insert writes only under a lease not
  yet retired (both below), and the final backfill leaves no open row
  without its lease's id or under a retired lease (it clears the
  retirement, or lists the row for a person, and the list must be empty).
  A lease granted after the list was read was granted, by Spanner's time,
  more than an hour after T, and its owner admitted its holds after that:
  none of them was sealed by the old key, or admitted by a revision that
  did not send the fields, whatever `created_at` its row carries from a
  request that began before the grant. So the question is good from the
  end of that backfill, which is when both askers come.

Each leased row costs its writers one index entry more, and its settle
moves that entry, a delete and an insert, where today it writes none; the
entry stays until the row is deleted. The mark's index costs a marked row
the same. A busy lease's entries share a key prefix, as its rows' keys do
not, and are spread within it by the rows' random ids. The cost is first
seen as the writers' release goes out, a revision and a node at a time,
under §4.6's pages and the database's CPU alarm, and that is where a hot
range under one lease would show.

So what still depends on a lease, or on a key, is counted by a seek, never
judged by time:

- A lease is retired only when its packs are done and no open row names it.
  Its closed row, which answers released for a hold no record names (§3),
  its drain log and its winners then outlive every row that may ask for them,
  and the stager, which drops a record for a retired lease, still stages a
  late one for an open row (§4.3). A row left open for a person keeps its
  lease with it.
- An envelope key is retired only when its 55 hours have passed (§4.3) and no
  open leased row was admitted before it last sealed.

Today a lease is retired at the auditor's close, when no pack is pending
(`fastpath/internal/store/close.go:119`), or when its last pack is marked done
(`close.go:324`), and neither looks at the rows. From step 4 each also requires
that no open row names the lease, by the seek above, in the transaction that
retires it. A seek finds only rows already written, and the edge writes its row
after the owner admits the hold, in a step a paused process may reach late
(`fastpath/internal/edge/decide_path.go:602`, after the admit at `:579`), as
Python's lease admission does after it asks the lease. So from step 4 every
leased insert reads the lease's `retire_at`, and its `admit_floor` in the same
read, in its own transaction, and writes the row only if the lease's row is
there and not retired, and the row's `created_at` is not before the floor
(the census above). The retiring
transaction writes that cell after its seek, so Spanner's serializable
transactions order the two: an insert that commits first is a row the seek
finds, and one that commits after finds the lease retired, writes nothing, and
fails as any insert may, which the edge answers by refunding the hold and
passing the request to Python (`decide_path.go:650`), as it does for a row
older than the floor. The read locks those two cells, which no renewal
writes, and adds one read to an insert that today sends only its mutations. Neither comes again for a lease a row kept, so the auditor
gains a retirement sweep. An index on the lease table,
`tr_lease_by_retirement` on `(state, retire_at)`, lists the closed leases not
yet retired by a seek on `state = 'closed'` and no retirement; no column is
derived for it. Every minute the
sweep retires each one whose packs are done and that no open row names, both
checked again in the transaction that sets its retirement. The workspace
shutdown check (`WorkspaceStatus.Done`,
`fastpath/internal/store/workspace.go:217`), which today counts open and
draining leases, the donors' holds, pending packs and staged records, also
counts a closed lease not yet retired as a reason it cannot finish, and the
overdue page names the row that keeps it.

The other Go paths that act on a lease's retirement, or say a workspace or
node is done, need no change:

- No Go path deletes a lease's row. Its table's deletion policy makes it
  eligible seven days after `retire_at` (`fastpath/schema/fastpath.sql:269`),
  so it follows the retirement.
- The stager refuses a record for a retired lease
  (`fastpath/internal/store/records.go:98`), and its sweep drops a retired or
  missing lease's staged records (`records.go:247`). Both read the
  retirement, which now waits for the rows.
- The node checks for a planned replacement and a forced exit
  (`NodeStatus.Done` and `NodeStatus.Closed`,
  `fastpath/internal/store/membership.go:196` and `:169`) count only the open
  and draining leases the node owns. A closed lease a row keeps needs the
  auditor, not its owner.
- `fastpathctl` says a workspace is done only through `WorkspaceStatus.Done`
  (`fastpath/cmd/fastpathctl/main.go:619`).

Step 4 adds the columns, their indexes and the sweep, before its reaper asks
the lease about every leased row: from then every open leased row needs its
lease's answer and its envelope's key, however long it stays open. Rows
admitted before the column existed get no exception. The order is:

1. The DDL, then the edge and then Python's leased admission write `lease_id`
   on every leased row they admit, each reading the lease's `retire_at` and
   `admit_floor` in the same transaction (above); an unleased authorize names
   no lease.
2. Wait until no old writer is left. The check: the deploy's active-revision
   read (`_active_revision.sh`) shows every region's serving revisions at or
   past the writer's release, and Cloud Run's request count shows no request
   served by an older revision for an hour. On every node that can admit,
   each admission and edge node, the deploy runbook's own check
   (`docs/runbooks/fastpath-deploy.md`, "Taking a pinned release", step 3)
   shows `/opt/fastpath/release` at or past the writer's commit and the
   running process's binary
   (`/proc/$(systemctl show fastpath -p MainPID --value)/exe`) the same as
   the installed `/opt/fastpath/fastpath` by `sha256sum`. The fleet audit
   checks accounting, not releases, so it is not the check.
3. The final backfill pass walks every open reservation, through the
   reservation table's index on `(settled, expires_at)` with
   `settled = false`, which counts every open row and stops at no limit. For
   each leased row with no `lease_id`, it opens the row's envelope with the
   front door's keys and writes the lease's id, and in the same transaction
   clears the retirement of a lease that was retired but not yet deleted. A
   row whose lease is already gone is listed for a person. A row admitted
   after step 2's check that the pass has to write means an old writer was
   still alive: the wait starts again.
4. Only once that pass writes nothing admitted after the check, and the list
   is empty, does the reaper change.

The tests start the reaper arbitrarily late after a backfilled lease closed.

Every reader of the mark is live before the first one is set, the settle
drain's service included: it deploys after the others and copies only the
settings listed for it, so each setting it needs joins that list. It refuses
an empty copy today, so a setting that may be empty, such as a workspace
list, is named there as one that may, and both the copy and the check after
its deploy read a setting Cloud Run stores with no value as empty.

To roll back past a reader, unmark first, on every router, and wait two minutes
for the edge policies that still mark to run out (§5.2). A process that paused
between its admission and its insert may write a marked row long after that, so
no count holds yet: run §4.1's census (`fastpathctl lease-census -yes`) with a T
past those two minutes, until it passes. Its floors refuse such a row. Then wait
until no marked row is open (the mark's index, §4.1) and no follow-up row (§4.5)
is pending, claimed or waiting to retry; today's drains cannot read either.
`fastpath_marked_settles` (§4.2) goes off after all of these, the census's hour
included, which outlasts every marked row's ticket. The
settlement status reads (§4.6) are not rolled back: a settled marked row has no
intent, so today's status read would call it not found. An open marked row is
one whose records nobody has written: one in flight, one whose winner the
auditor has not reached, or one held in §4.4's table, which stays unsettled
until it is written, so its entry stays among the open ones too. Both are counted, not timed.
The auditor's packs are not: unmarked leases add one every second, so that
count never reaches zero. Step 4 has its own way back, writers first, its
zero-reap settle handlers kept until the zero-reap gate finds no marked row
(§4.4).

### 4.2 A marked settle

On either wire, and in `sync` mode, Python reads the row, checks and prices as
today. Then it asks the lease, with the full record (§4.3), and answers only
what the lease says:

| The front door says | Python |
|---|---|
| this settle won, now or before | answers that it is finished, with the winner's facts, and writes no intent or records |
| the lease decided otherwise (refunded, released, reaped, or a closed lease's zero reap) | writes those records and says so |
| anything else: recorded in the drain log, failed, a closed lease with no outcome yet, no answer | writes no intent or records and answers retry: `sync_required` on `async-v1`, and a 503 in `sync` mode and on the older wire, as `sync` mode's is today; never pending (below) |

Which settle won is told by the full record: two bodies that make the same one
are the same settle, though their hashes differ, such as two that split the same
cached tokens another way at the same cost. Each is answered finished with its
own hash, since nothing that is kept tells them apart, and the lease charged one.

An answer that contradicts itself is no answer: an uncharged end that tells an
amount, or one that tells both a winner (`Kind`, `Charge`) and a disposition
(`Outcome`, `Cost`), or either with a status that has none. Go and Python hold to
this alike (`fastpath/testdata/heartbeat_fields_answers_v1.json`). It holds for a
settle that is not marked too, which takes one as it takes a front door that
failed; no front door gives such an answer.

So a marked settle never writes an intent, and every answer Python gives it is
the lease's decision or a retry. Its only write is the front door's: a
drain-log row when the owner is out of reach, which may raise the lease's
allocation, as today. Nothing is accepted before the lease decides,
so no answer can be overtaken, and the lease's order is the only fence:
between two bodies, two wires, a settle and a refund, Python and the edge. An
intent could not be fenced. The owner decides without reading the intent
table, and the lease's order puts the owner's records before a drain-log row
no owner has adopted (§3), so a body the drain log took while its owner was
out of reach could lose to another the owner decided before adopting it, after
the first was told it was accepted.

The gateway keeps its copy until an answer is final, and retries the rest;
§7's safer copy comes first (step 5). Once the auditor has written a winner's
record, an append that finds an earlier row of its authorization is answered
from that record (step 6), so a retry can stop before its lease closes. It
does not always stop as soon as the lease decides: the auditor writes a pack's
records together, and until step 8 one full record not yet staged holds up
every winner of its pack, refunds too (§4.3). A retry is told `recorded` until
the record is written or the lease closes, and each one publishes its body
again and reads the lease and the log again. The read of the record is of one
authorization's own rows: the stored winner is in its lease's packs, which can
be thousands, and of the settles only an append a closed lease refuses reads
those. A status or recovery read (§4.6) of a row that is still open does too, by
the lease's own key, each time it is asked and the owner has no winner to tell. A bad
minute is then the gateway's retry, not an error, and a lease whose owner is
gone decides once it drains.

A marked settle never uses the memory handoff, and neither does a marked row's
refund, since neither would be durable there. Reading the body and the checks
keep the handler's 2 s limits; only the call to the lease gets the older wire's
time limit, so the route's outer limit grows by that call alone, and a settle
that is not marked keeps today's limits. The `async-v1` checks that protect the
intent table (its health, a workspace's pending total, the regions that may
write it, the ticket's `async_eligible`), and the memory handoff's own caps
(`src/trusted_router/services/async_settle_memory.py:86`), do not apply: a
marked settle writes no intent.

With no intent, a retry must be priced, even after a deploy
removed its endpoint from the catalog, or the gateway's replay would get an
error and the hold would end uncharged (§3). So a marked settle on the older
wire is priced and composed from the row's frozen facts, as today's intent
drain composes one: the pricing snapshot the row stores, the endpoint and
model ids it froze, and a retired endpoint's provider read from its id. Which
of the row's endpoints it is never depends on what today's catalog lists. A
retired one is refused, as a retry, only against a heartbeat that named another.
None has to have named it: a gateway heartbeats a stream from before its head, at
the one route it selected, and its settle names the same, so a heartbeat still on
its way could name no other, and one that was lost would be waited for for good. A row
with no pricing snapshot is not marked. An `async-v1` settle carries its frozen
prices already. So a retry proposes the charge that the first try did, but for
one price that is not the row's, as today: a stream that OpenAI's own endpoint
says it served at its priority tier, though the request asked for none, is
priced by the priority prices in the code. Those change only with a deploy. A
retry across one can propose another charge, and the lease answers it with the
charge that won.

A marked settle's ticket has to agree with the row, and not just with the
terminal: the workspace, the key, the reservation, the invocation nonce, and an
endpoint and a model that the row admitted. The auditor holds the record to the
row, and would refuse it after the lease had charged it. A ticket that differs is
refused, 401, in both modes. A row that is not there could be marked, so that is
a retry, 503, and never the memory handoff, also when an intent for it is there.

Nor is a marked row taken that is not as its authorize or its end writes one: a
column that says something else than the payload, a member that is missing, of
another kind, or one that no row has, what no marked row is admitted with (no
frozen prices, boot key, counts or end of life, a partner's model, a receipt's
fee), or an end in none of the ways there are, such as with another request's
generation or in another region. The one reader of a row refuses it, so no wire
charges by it or tells of it, and an error names the row. Each answers 503, which
is a retry: a settle and a refund on either wire, a heartbeat, a settlement's
status, the gateway's reads of what became of a request, by the authorization's id
and by the request's, and the customer's own read of a request's billing. So no
request that this reader would refuse is marked: its authorize goes by the same rule,
and one that asks for more tokens than a column holds is settled as today. A row whose payload and columns differ in its mark, its id or whose it is
is refused so too, marked or not, and so is any that
its column says is a lease's and that has no envelope to ask that lease by:
settled as an ordinary one, it would charge the workspace beside the lease. Only
the workspace and key in the columns are told that such a row is there. An
intent for one stays until the row is mended. What an intent of an older process says
served the request is held to what the row let in, before a lease is asked of it
and before a hold reaped at nothing gets its records from it. The endpoint that a
reap says it charged at is held so too: one that the row did not let in is an error and a retry,
with nothing written, for a settle, a refund, the drain and the reaper, and so is one
whose counts add up to more than a column holds. Any lease's heartbeat of such counts
is refused, 400. A heartbeat sent again is held to what the row kept of it, its usage
and its endpoint, and where they differ the row cannot be read. And a whole
number past an INT64, the row's or the settle's, is in no record that is sent: no
column holds one, and Spanner refuses the JSON of most, so the rows could never be
written. Nor is such a number in the records of a hold reaped at nothing, also when
they are made of an intent from before, which waits for a person with the attempts
that it has. A heartbeat's facts are in its
columns alone until the row ends, so the reader holds only that they are all there
or none is, from a count of 1 on: what they say is held by what goes by them, the next
heartbeat, and a settle of an open row on the older wire at a retired endpoint, which
is refused against another that they name (above). Every other settle goes by none of
them, and a leased row is reaped at its owner's snapshot. Beyond these an intent's columns are the settle, as they are for the
drain today: its charge is not made again from its body's counts, nor its endpoint
held to the body's. The rules above are the auditor's own: `fastpath/testdata/marked_rows_v1.json` has every row that
Python takes of some two thousand changed ones, and the auditor has to write each.

What a row was admitted with cannot all be told by the row: its estimate, its
idempotency key, of any form, its fingerprint and its reservation's id read as well changed as not, and the
auditor, which has the reservation too, would not write by them. So the authorize
of a workspace whose settles are marked sends the lease a digest of them, the
*admission*: the SHA-256 of the authorization's id, the reservation's, the
idempotency scope, the fingerprint and the estimate. The owner seals it in the
envelope. The authorize of any other workspace sends none, and its envelope is as
it was.

Python cannot open the envelope on a row, so it sends what the row says of its
hold with every call for a marked row, a heartbeat's too: the admission made again from the row, the
lease and the end of life. The front door opens the envelope and answers
`invalid`, and asks no owner, when it was not sealed for that row as it now is,
which includes another request's envelope and one with no admission. That is a
retry, and an error that names the row. A heartbeat's is the refusal that it is
today when a front door cannot open its envelope (`heartbeat_divergence`), which
stops the stream: no settle of that row would be taken. The auditor holds each row to the
admission in its envelope too, and a marked row always.

The envelope of a marked row can be on a row with no mark too, whose settle would
then charge the marked one's hold. So a router that answers marked settles
(`fastpath_marked_settles`) sends the admission, made from the row, with the calls
of every other leased row as well, and says that the row has no mark. The front
door answers `invalid` when the envelope has another admission, and takes it when
it has none, as that of a request admitted before its workspace was marked, or in
one that is not.

A front door of a release before this one refuses a call that has it, 400, and
the call is a retry too. One refuses an authorize that sends an admission, and
such a release opens no envelope that has one. So every node, and the load
generator, runs this release before any router answers marked settles, which is
before the first workspace is marked, and none goes back to an older one until the
last hold with an admission has ended and no router names its rows. A router of an
older release writes the payload of a row without its mark, also of one that ended
at nothing long ago and whose settle comes late (§4.4), and then nobody can read
that row. So once a row was marked no router goes back to one while any marked row
is left, open or settled, which is 30 days after the last (§4.4): the way back is
the setting and the lists (§4.1), in this release or a later one.

On a wire that carries a ticket a settle has two seconds for its own work, as
today. The time that its call is with the front door is not part of them, since
that has a limit of its own: the checks before the call, its record, and what is
read and written after it are.

Python asks the lease only for a settle it would accept fresh today. On
`async-v1` outside `sync` mode the checks run in today's order: the switch
that turns the wire off and the ticket's expiry, then the ticket itself (a
live ticket with the wrong authority epoch or journal region is refused, 401,
as today), then the pilot's workspaces. A settle that fails one gets today's
refusal, `sync_required` or the 401, and is never asked of the lease, so turning
the wire off, revoking tickets or removing a workspace still refuses new
settles. It is told no more, though the row may be settled: the gateway asks in
`sync` mode at once, which has the answer. An expired ticket is one of them.
`sync` mode verifies the ticket's
signature and its binding to the terminal, allowing expiry, as today, and not
the epoch or journal region. Both modes therefore need the key that signed the
ticket for as long as the gateway can replay it (§5.1).

Once the lease has decided, a retry is answered with its decision, whichever
wire it uses, and even if its body differs, though one whose body differs from
the winner's waits for the winner's record to be on the row (below). Each mode answers in the shape
the gateway takes
(`qcp:enclave-go/internal/trustedrouter/async_settlement.go`):

- **`async-v1`:** a 409, as today. The gateway then stops trying `async-v1` and
  asks again at once in `sync` mode (`asyncSettlementAttempt`, line 406). A 200
  carrying `sync_required` would switch it to `sync` at once too (line 422),
  but an ordinary settle-shaped 200 would not do: that mode reads a 200 only as
  a duplicate acceptance or `sync_required`, and anything else as unknown,
  which it tries in `async-v1` three times in all and then asks in `sync` mode
  (lines 434, 259 and 268). Once the row is settled the lease is not asked, and
  every body gets the 409, the winner's own too.
- **`sync` and the older wire:** the plain settle shape, settled or already
  settled, with `cost_microdollars` even when it is zero, which the gateway
  takes as final; without it the `sync` decoder refuses the answer
  (`qcp:enclave-go/internal/trustedrouter/settlement_cost.go:5`). The `sync`
  decoder takes an acceptance only with its own body's hash
  (`decodeFinalSettlement`), so a body that differs is never answered with one.
- **The bucket:** the gateway's queue and bucket replay only the older wire's
  body, and the sweeper files a 409 as dead for a person
  (`qcp:enclave-go/internal/settleoutbox/sweeper.go`), so the older wire never
  answers a decided retry with 409.

The tests: `test_decided_retry_other_body_async_v1_409_then_sync_final` and
`test_decided_retry_other_body_older_wire_plain_final`.

Python never answers a marked settle pending. The gateway takes a 202 whose
acceptance is pending, with its own body's hash, as final at once and stops
retrying (`asyncSettlementAttempt`, line 426), and the older wire takes any
answer below 400 so (`qcp:enclave-go/internal/trustedrouter/client.go:1825`).
In the durable outbox mode an intent makes that answer durable before it is
given; production runs the memory handoff (`scripts/deploy/rollout.sh:965`),
whose 202 follows an insert in memory
(`src/trusted_router/services/async_settle_memory.py:90`), and a crash can lose
it (§3). A marked settle has neither, so a pending answer before the lease
decides would end the gateway's copy with nothing durable, and a later zero
reap would lose the charge and its records. Every answer Python gives a marked
settle, and what the gateway does with it, by line of `async_settlement.go`
unless another file is named:

| Python's answer | On `async-v1` | In `sync` mode | On the older wire |
|---|---|---|---|
| this body won, and its record is not on the row yet | 200, a duplicate acceptance with this body's hash and the final settlement, settled, with the winner's cost, built from the lease's answer in the shape `response` gives a finished intent it resolves (`src/trusted_router/services/async_settle_handler.py:179` and `:197`); today only the outbox mode resolves one, and the memory handoff's duplicate is a pending 202 (line 304): final (lines 415 and 416) | 200, the plain settle shape with its cost: final (lines 324 to 327) | 200, the same: final (`qcp:enclave-go/internal/trustedrouter/client.go:1387`) |
| decided otherwise, or a winner's record is on the row, also this body's own | 409: `sync` at once (lines 406, 259 and 268), if the budget has time left (below) | 200, the plain shape, already settled with the lease's outcome and cost: final (line 327) | the same: final |
| no durable decision yet, or another body won and its record is not on the row yet | 200, `sync_required`: `sync` at once (line 422), if the budget has time left (below) | 503: tried up to three times while the budget lasts (lines 317, 285 and 292), then the older wire in the same call (line 271) if time is left; a budget spent first ends the call with no older-wire post, soft (lines 285, 293 and 311) or, after a third try whose body read failed, hard, with the switch to the older wire stopped by the spent budget (lines 320 to 322 and 271), and the copy recovers it (below) | 503: retried within 28 seconds (`qcp:enclave-go/internal/trustedrouter/settlement_retry.go:56`), then queued and parked (§4.3); never final |
| a ticket refused for its authority epoch or journal region, 401, as today | unknown: up to three tries, then `sync` (lines 434 and 259), each while the budget lasts (below) | not checked: `sync` mode allows expiry and checks neither, so it answers as a row above | carries no ticket |
| a ticket refused for its signature or its binding to the terminal, 401, as today (`src/trusted_router/services/async_settle_handler.py:117` to `:126`) | unknown: up to three tries, then `sync` (lines 434 and 259), each while the budget lasts (below), which refuses it again | a rejection, not final, and soft (lines 324 and 278), so no fall back to the older wire in that call, which only a 5xx, a network failure while the budget lasts, or a body that fails to read earns (lines 311 to 322 and 271): the settle fails (`qcp:enclave-go/internal/trustedrouter/client.go:1367`) and only its older-wire copy recovers it (below) | carries no ticket, so is never refused so |
| pending, a 202, never given | final at once (line 426) | a rejection, not final (line 324) | final, as any answer below 400 (`qcp:enclave-go/internal/trustedrouter/client.go:1825`) |

Every step the table takes after an answer, another try, `sync` mode, or the
older wire in the same call, needs time left in the settle's one budget:
`Settle` gives `async-v1`, `sync` mode and the older wire's fallback 28 seconds
together (`qcp:enclave-go/internal/trustedrouter/client.go:1364`). Once it is
spent, `sync` mode stops before its next try or in its backoff
(`async_settlement.go:285` and `:292`), and a transport failure after it reads
as soft (line 311). One branch is hard whatever the budget: a body that fails
to read (lines 320 to 322). So a third try whose headers arrive in time and
whose body stalls past the budget switches the call to the older wire (line
271), but that post is made under the same spent budget (`client.go:1364`), and
its request is bound to it
(`qcp:enclave-go/internal/trustedrouter/client.go:1721`), so it fails before it
reaches the router. Either way the call ends with an error and never posts the
older wire. An answer that arrives in time is handled as its cell says, so the
final cells need no time after it; a call the budget ends first is recovered,
as a signature refusal is, only by the settle's older-wire copy (below). The
test, in the gateway with step 5's release:
`TestSettleBudgetExhaustedRecoversThroughParkedCopy`, in which a test server
answers `async-v1` with `sync_required` and holds `sync` mode until the budget
is spent; `Client.Settle` returns a soft error and posts nothing on the older
wire, its older-wire copy is parked, and the sweeper's replay, to a server that
answers as a lease that has decided, is final; and a second case in which the
third `sync` try's headers arrive and its body stalls until the budget is
spent, so the call switches to the older wire, the test server receives no
older-wire post, and the parked copy's replay is again final.

A signature or binding refusal does not clear on its own: `sync` mode checks
both, as `async-v1` does, so a ticket signed with a key Python no longer
trusts, or bound to other terms, is refused in both modes, and the gateway's
call ends with an error. Only the settle's older-wire copy, which carries no
ticket, can then reach the lease. From step 5, which every mark follows, a
settle that fails once is parked in the gateway's bucket, whatever its kind
(§7), and the sweeper replays its older-wire body with no age limit, treating
a 503 as a retry (`classify`,
`qcp:enclave-go/internal/settleoutbox/sweeper.go:573`). Each gateway lists a
page of the bucket every minute, and a replay that failed is eligible again
within one to two minutes (`DefaultSweepInterval`, `DefaultLease` and
`backoff`, `sweeper.go:45`, `:50` and `:469`). Each replay asks the lease,
priced from the row's frozen facts (above), so the settle is final at the first
replay after the decision, once the winner's facts are readable: a replay whose
body is not the winner's is answered from the row, and gets retry until the
winner's record is written there (below). If the lease decided otherwise
first, the replay gets that decision (§4.4). A replay after retention deleted
the rows, 30 days after they were written, gets a 404, which the sweeper files
as dead (`sweeper.go:584`); the rows were recorded first, since only a writer
of them starts their retention (§4.4). Before step 5 the copy waits in the
gateway's queue first (§4.3), and no workspace is marked then. The tests:
`test_marked_sync_settle_signature_refused_then_older_wire_replay_finishes` and
`test_marked_sync_settle_binding_refused_then_older_wire_replay_finishes`, in
which the `sync` answer is a 401, with nothing written and no lease asked, and
the same settle's older-wire body then asks the lease and is answered finished;
and `test_marked_settle_lost_reply_other_body_waits_for_winner_record`, in
which body A wins at the lease and its reply is lost, body B, which differs,
comes on the older wire, as a refusal of its ticket would send it, while A's
record is not yet written, and gets a 503 until it is on the row, then is
answered finished with A's facts, never B's. The golden cells cover the gateway's side.

So no answer is final before the lease decides, and every answer before then
moves the gateway toward `sync` mode or the older wire, both of which ask the
lease again, or, for a signature or binding refusal or a spent budget, toward
the older-wire copy alone. The gateway tries `async-v1` only on a settle's
first call, and only with the ticket's margin left (line 251), so an expired
ticket mostly arrives in `sync` mode already. The tests:
`test_marked_async_v1_settle_without_decision_answers_sync_required`, for a
drain-log row, a closed lease with no outcome and no answer, and
`test_an_expired_tickets_marked_settle_is_answered_sync_required_and_then_finished`,
each a 200 with `sync_required` and never a 202; and golden answers, one per
cell of the table above, which a router test writes and a gateway test,
`TestMarkedSettleGoldenAnswersClassify`, shipped in step 5's release, runs
through `asyncSettlementAttempt`, `snapshotSyncAttempt` and the older wire's
decoder against a test server, asserting each cell's outcome, the pending 202's
finality included, as the check that the test can fail.

A marked row's refund never goes through the memory handoff (above): on
`async-v1` it gets `sync_required`. An older process may have left an intent of
its own. Where today looks for one first, when the ticket has run out, the wire
is off or the request is of a kind that the wire does not take, that intent's
pending or finished state is the answer, as today; a refund with a live ticket
comes to it in `sync` mode.
Otherwise it is as today, and meets a settle
at the lease as it does today: on the older wire its intent is committed before
it answers, and a fresh one in `sync` mode writes none, so that one the lease has
not decided gets a retry. When the settle won, the refund's own answer is today's,
a retry in `sync` mode and pending on the older wire, until the winner's row is
written, and its intent is marked done with nothing written by the drain, since
the auditor writes the winner; today that refund is left undecided (§3). A refund
in `sync` mode that meets an intent of the older wire gets today's 409.

All of it is behind `fastpath_marked_settles`, which the settings require before
they mark anyone, and which requires `fastpath_full_record`: with it on, each settle that carries a ticket reads its row
for the mark before the handler keeps it, and gets a retry when that read fails.
It is on in every router before the first mark, and goes off only after the last
one, by §4.1's order: no marked row may be open, nor may the ticket of one be
live. With the switch off, a late second body on `async-v1` is accepted as any
other is, into memory or an intent, where a marked row's gets the winner's
answer or a 409. A ticket ends four minutes after its authorize (it lives
`async_settle_ticket_ttl_seconds`, five, from a minute before), and §4.1's census passes an hour after its
T at the earliest, so a switch that goes off after it has no such ticket left.
A settle on the older wire, the drain and the reaper read the row in any case,
and need no switch.

A finished answer, on either wire, states the winner's facts, never a losing
body's. The owner's answer carries the winning record's digest (step 6). When
it is the digest of the record Python sent, the answer is built from that
record and the row Python read; with that digest and another charge, which no
owner answers, it is a retry, since the auditor would refuse the record. When
it is not, a retry whose body differs, it is built from the row, once the
auditor has written the winner's record there, and until then is a retry. A
staged record that does not match its row is never written (§4.3), and the
retry waits until a person writes the row. Python does not read the row again
for a winner it sent, as today's already-settled reply does, since the auditor
may not have written it.

### 4.3 The full record

Python sends the rows it would have written: the finalized authorization, the
generation, the activity event, the benchmark and the key usage. It reads no
setting for them that today's settle does not, and the record says nothing
about follow-ups (§4.5), so a setting changed between retries cannot change
its bytes. The auditor composes nothing, so it cannot disagree with Python
about what happened. It picks only the key's usage shard, from the key's shard
count, which it reads by primary key with each batch, with today's fallback to
shard 0 for a deleted key or a missing shard. Each wire's record carries what
today's settle on that wire writes, no more: an `async-v1` settle carries no app,
metadata, client, latency or gateway request id, which its strict shape
refuses. Its record then has what today's `async-v1` generation has for them:
the default app, the authorization's app id, and the default elapsed times
that `Generation.from_settle_body` fills in. Missing input is not an empty
field. Step 7 compares each record with today's rows from the same wire.
A record over 2 MiB, a conservative cutoff below what the front door's 4 MiB
body bound refuses once base64 makes it a third larger, which a settle's
unbounded text fields can reach, goes as today's short record with no origin,
and is logged without its content. So does one that cannot be made. A marked
row's does not go at all in either case, nor does one whose row the auditor would
refuse its record for, since the auditor would have nothing to write the rows
from (`fastpath_settle.marked_record`): the settle gets a retry each time, and
its hold ends as one that never settled. An elapsed time past what a
timestamp holds leaves the row's own time. Both are the same from every path.

The generation names its provider by the display name the catalog gave when
the settle's intent was made, kept in the intent, so a retry or a drain of a
stored intent sends the same bytes after a rename. An intent that could not
keep it, for want of a name to be had or of room in its row, goes without, as
one made before the record was on: a drain of it names the provider as the
catalog then does. A synchronous settle that
finds no stored intent makes its own each time: retried after a deploy that
renames its provider, its record names the new one, and the front door takes
it for another terminal (§4.5). The lease's first row wins and a later row
raises nothing, so the charge and the rows are unchanged; the lease can keep
one more drain-log row, and one more staged record until the lease is cleaned
up. Holding the name across that retry would need the name from the
authorization, which neither the signed billing snapshot nor the
authorization row carries today.

The same settle, from the same stored intent that keeps its provider's name
and the same record format, always makes the same bytes, with its times from the row and the settle, never the clock. Only retention times are the writer's,
stamped outside the bytes as Python stamps them today: the time of the statement
that settles the row, and for the two events the commit's. A retry then
adds no second row to the drain log, which from a node older than step 6 would
hold more of the customer's balance. A retry on the other wire is a different
body and may make different bytes, so the drain log raises a lease's
allocation only for an authorization's first row (step 6, Go first): a later
row never wins in the drain log's order, and an owner's record that wins is
raised by the owner.

The record has fixed, versioned fields and cannot name a table. Where a settle
came from (the route and its wire, the drain, or the edge) is not in it: it
travels beside the bytes, as an attribute of the record's message and on the
terminal the owner or the drain log takes. The pack keeps the winning
terminal's origin, and the auditor writes it on the authorization's row, in
`settle_origins`: the winner's first, then every other origin the staged
record had merged when the auditor read it (its `origins`). An origin merged
after that is a retry's after the win: the stager counts it and the row
does not keep it, since what is read of a row is its winner's: the settle
writer checks it when it writes a settle again. So the same
settle's bytes, from the same stored intent that keeps its provider's name, are
the same from every path, and
every winning settle keeps where it came from.

The auditor opens the envelope on the row, with the front door's current and
accepted envelope keys, which step 8 passes to it (its nodes pass it none
today). The rotation runbook keeps today's rule, a key accepted 55 hours after
it last sealed, and from step 4 adds §4.1's: no open leased row, marked or
not, was admitted before the key last sealed. The second rule is the one that
holds a late replay. The runbook gives 55 hours for a queue that retries for
about 52. The gateway's queue gives one settle six tries, each within 28
seconds (`qcp:enclave-go/internal/trustedrouter/settlement_retry.go:13`), but
it holds up to 1,024 and works them one at a time
(`qcp:enclave-go/cmd/enclave/settlement_retry.go`), so a settle can wait in
memory for hours, and it then parks the settle in a bucket whose sweeper
replays it with no age limit
(`qcp:enclave-go/internal/settleoutbox/sweeper.go`); the bucket ages out only
replayed objects (`qcp:infra/gcp/settle-outbox/main.tf`). An envelope names no
key (§3), so the second rule goes by admission time, and is counted a lease
at a time by `tr_gateway_authorization_by_lease` (§4.1's census), not read
from the reaper's scan, which is no census. Step 8 adds a third rule: every pack
that had work pending as the census passed is done. The auditor opens the
envelope of every settle that it writes, finds written or leaves to Python, so a
settled row, which the census passes, needs the key too until its pack is done.

A record whose lease, authorization, workspace or key is not that row's,
whose charge is not the winner's, or that cannot be read, is never written: it
moves to §4.4's table and pages, and does not hold up its batch.

A winner whose record is not staged waits, as today, and the pack's other
winners are written meanwhile. Its pack stays pending, so every sweep comes
back to it, and `pending_work_overdue` names the pack after ten minutes and
each hour from then on. Nothing more is needed for a record that comes late,
by hours or by weeks: the winner's pack is not done and its row is open, so its
lease is not retired (§4.1), and the stager still stages the record.

The record topic, the stager's subscription and the archive's subscription
keep messages 31 days, Pub/Sub's most (`infra/fastpath.tf`), and the archive
keeps every record it has written. Two pages watch the two subscriptions that
keep a record until it is safe: when the oldest unacknowledged message on the
stager's or the archive's subscription is older than one hour, and a louder
one at seven days. Each names its runbook step. A confirmed settle's
generation record and key usage are then lost only if both the stager and the
archive stay down for 31 days, through both pages. The charge itself stays in
the lease's books, and the daily check (§9) finds a charge with no record.

Once the stager's subscription has dropped a message, after its 31 days, the
way back is a person's: they find it in the archive and publish the same bytes
to the record topic again, and the stager and the pack's next sweep do the
rest. No code searches the archive. It would be needed only after 31 days of a
page that nobody answered, and it would be the least tried code of all. The
archive's files are named by the minute they were written. Its own
subscription keeps a message it has not yet written for 31 days and then drops
it, so a record published at a time T is in a file written between T and 31
days after T, or nowhere; the lag alert bounds nothing. When the terminal was
logged bounds nothing either: an owner holds a terminal back behind records it
failed to publish, and logs it later. So the front door carries the full
record's publish interval, from when it began publishing to when the publish
was acknowledged, beside its digest: on the owner's terminal, on the drain-log
row and in the pack. The message's own publish time lies inside it. The search
goes through the files in name order from a minute before the interval begins,
for clock skew, to 31 days and a minute after it ends, and matches each
message's authorization attribute and the digest of its bytes. The interval is the
winning terminal's, and an earlier try of the same settle can have published the
same bytes: only a search of the whole archive says that there is none. The owner's
terminal record gains the interval as it gains heartbeat fields (§5.2): every
reader takes the new fields in one release, and the owner writes them in the
next. A reap's record carries no interval, and its row is Python's to end.

### 4.4 One writer

| The lease's decision | Who writes the records |
|---|---|
| the settle won | the auditor |
| refunded, released or reaped | Python, after asking the lease |

A lease decides once, so only one of them writes. As a second fence, both
write under today's guard: one transaction claims the authorization and its
reservation, each only if unsettled, and books the key usage. A redelivered
record finds its row settled and books nothing.

The auditor makes Python's writes, with their guards and values: it keeps
heartbeat fields already on the row, books a deleted or resharded key as
today, and takes the usage's windows just before it books it, after the
claims, as Python does. It makes them per batch, not per winner, since today's
outbox inserts stamp the commit time and Spanner then refuses a second write
to their tables in the transaction (§3). So each table is written once per
batch: one set-based statement per table claims the batch's rows, each only if
unsettled, and returns which it claimed; the key usage of the claimed winners
is booked summed per key, shard and window; and the rows that carry the commit
time are written as mutations for the claimed winners only, which Spanner
applies at commit. Golden tests hold a batch's rows to what Python's
statements write for the same winners, and a test commits batches of several
winners, sharing keys and workspaces, against Spanner. Whoever writes also
starts both rows' retention, unless an intent of theirs is unfinished; that
intent's completion then does, as today. Today's leased finalize starts it
only through an intent's done mark, so a writer with none, the auditor or the
reaper, starts it in its own transaction (step 4 for the reaper).

- A row already settled is dropped from the batch, with its key usage, and is
  not an error: each row's count is checked apart.
- A missing row, or one settled with another outcome or another cost, pages.
  It moves, with its record, to a table of its own, `tr_lease_quarantine`, in
  the transaction that finishes its batch, so neither blocks the other nor
  expires with the lease.
- One whose rows Spanner refuses is not moved: nothing says whether it is the
  settle or the tables. Every settle of a batch that failed, for whatever reason, is
  from then on written by itself, after all the others, the one that has waited
  longest for its turn first, and so is each of a group whose reads were refused. So
  it holds up no other, and it waits in its pack and is tried again, as one does
  whose record is late. The same page names the pack, and a line of the auditor's
  names the settle. A sweep has only so many groups of a pack refused, and ends at a
  failure that is no refusal, which the next would most likely have too. After a read
  of several that failed so, which says nothing of a settle, half as many are read at a
  time, down to one, which then waits for its turn, and twice as many again after each
  group that was read and something was finished of. After a read of one alone that
  failed, a refused read or a failed write of rows, and at the end of a sweep, it is as
  many as ever.
- Only the envelope sealed on a row says whose winner it is. A record names its
  row by an id that its writer chose, and the row's workspace, lease, outcome and
  cost can all be another request's with the same. So nothing is settled, found
  written or left to Python before the row's envelope has been opened and found
  to be this winner's. Nor is an open row left to Python that says it was admitted
  with something else than its envelope was sealed with: the front door acts on
  the envelope of no such row, so no settle of Python's could end it.
- The auditor marks its work done only after that transaction, so a crash
  repeats it harmlessly. A quarantine is skipped only when its transaction
  finds the winner already recorded, its row settled with that outcome and
  cost, so a worker that finds missing a record another worker already wrote
  and dropped does nothing. A marked row is so recorded only if it has what that
  transaction writes: its payload is, to the letter, the one that the settle writes
  of its record and the row's heartbeat, its request id is in its column too, its
  first origin is the one that the winner came by, if the lease knew that, and its
  reservation, unless retention has deleted it, is settled with it. Python reads no
  row that is damaged, so none is to pass for done. Its generation is not looked for,
  which retention can have deleted too. What its
  admission wrote in other columns is not compared again, nor what it was admitted
  with: that payload has the envelope, which was opened as this winner's, and no
  lease takes a terminal of a marked row that does not name it. A missing row, or one settled otherwise, is
  quarantined whatever its state, marked or not, and the entry of an open row
  with no mark in either of its places goes, since Python writes it: however else
  that row is damaged, such as by a member its payload lost, is Python's to find,
  as it is with no writer here. One that has
  lost one of the two stays, since neither may. A winner whose record is not
  staged is never given to the writer, which needs the record to tell the row: it
  waits (§4.3). An entry is kept by the lease's id for the
  authorization, which the pack has: the row has an id of its own (§3), which
  only the record or the row's envelope ties to it.
- A batch's size is set from the worst case per winner (every table, its
  indexes, the open rows' index entries that settling moves, and the follow-up
  rows) under Spanner's mutation limit, not today's thousand rows. A
  quarantine write is idempotent, so a batch sent again, or each of its settles by
  itself, writes each once. A member tells of an entry once its commit is answered.
  One that stops in between leaves that to the pack's next sweep, by any member, which
  finds the entry and tells of it. Only if another had finished the pack by then is it
  told of by nobody, and for that the pack must have waited past its rows' thirty
  days, and its page with it. A batch takes workspace and key rows in one order, so the pending
  workers do not deadlock. A key's shard that has no row fails the commit,
  which is made again with that usage on shard 0, as a read between the two
  finds. A key with no row of counters at all, which deleting a key does not
  leave behind, has its settles' rows written and their winners kept in
  `tr_lease_quarantine` in the same commit, so that no charge is lost untold with
  a reply. The nodes split the packs by lease, and so do each node's workers.
  Still two nodes can work one pack at once, when one takes a lease over or their
  views of the members differ. Correctness rests on the guards, not on that split:
  a claim only if open, an idempotent quarantine, a pack marked done once. A test
  replays one pack on two nodes at once.

Before any row is marked, the reaper learns to ask the lease about every
leased row, as it already does for a stream with heartbeats, and to record
what the lease decided when it ended the hold uncharged or with a snapshot
(step 4). It tells the auditor's zero reap from a snapshot reap by the
lease's answer, not the row: Python commits a heartbeat to the row before it
forwards it to the owner, so a row can show a heartbeat the owner never logged,
and the auditor then reaps it with snapshot sequence zero, or at an earlier
heartbeat than the row's. So step 4 brings §5.2's first and third changes
forward: the owner logs every token count and the endpoint on every
heartbeat; the owner, the auditor, the stored winner and the lease's record
keep the last snapshot through a reap; and the front door's terminal and
disposition answers carry that snapshot with its owner sequence. A reap with
sequence zero has no snapshot, whatever the row shows. A reap with a snapshot
writes its records from the answer's snapshot, its counts, endpoint and
charge, never from the row's heartbeat fields, which may be a later heartbeat
the owner never logged. The readers come first, as §5.2 has it: every Go
reader takes the new fields, then the owner writes them, then the router
sends them. The reaper changes only once no open stream was admitted before
the router sent them, counted a lease at a time by the lease index (§4.1). The tests:
`test_heartbeat_committed_forward_failed_reaps_as_zero`, and
`test_heartbeat_committed_forward_failed_reaps_earlier_snapshot`, in which
heartbeat 1 reaches the owner, heartbeat 2 is committed to the row and its
forward fails, and the lease reaps at heartbeat 1: the reap's records carry
heartbeat 1's counts, endpoint and charge.

It pushes the expiry out while the lease or the auditor is not finished, so
such rows cannot crowd its scan, and pages when one is overdue. A settle the
lease says won with no intent keeps today's handling, logged as settled
without an intent and left: before step 6 no record Python can read has its
usage, and an unmarked winner's records
are Python's. A marked row whose lease says the settle won is the auditor's:
the reaper pushes its expiry, and never logs it as settled without an intent.
No one finalizes a losing refund with only the winner's cost.

The auditor's zero reap ends a hold uncharged, and the settle's records have
no other writer, so a settle that arrives around it adds them, in any order,
and every order ends with the same rows: the refund outcome, no charge, no
key usage, and the settle's records at no cost, each written once.

- **The mark.** Every writer that records a zero reap's refund marks the
  row's refund as a zero reap's, in the same transaction, in a column step 4
  adds: `zero_reap_at`, that commit's time, which Spanner writes (the
  column allows a commit timestamp, and a transaction that stores one reads
  the table no more), null on every other row, with a null-filtered index,
  `tr_gateway_authorization_by_zero_reap`. The
  writers: the reaper; a settle; and a refund on either wire, inline on the
  older route or through the refund drain, which today passes no generation
  and stores an ordinary refunded outcome. No path records that refund
  without the mark.
- **A settle after the mark.** A settle that finds the row settled with that
  mark, on either wire, the older route, the `async-v1` intent apply and a
  marked settle alike, asks no lease and writes the settle's records at no
  cost, listed below, under the generation id the authorization fixes, in one
  transaction. That transaction's update of the row requires the mark and a
  null `finalized_generation_id`, and sets it, so the records are written only
  while the row names no generation. It claims nothing, books no key usage,
  changes no outcome, and answers the refund. Today each of those paths returns
  at a settled row, and finalize refuses one.
- **A settle first.** It finds the lease's zero reap (the answer's sequence
  zero) and records the refund with the mark, and nothing else, in one
  transaction. Then it goes on as a settle after the mark, above, and that
  second transaction writes its records. A crash between the two leaves a
  marked row that names no generation; the pending intent, or the gateway's
  retry where there is none, finishes it as a settle after the mark. A reaper
  or refund after the first transaction finds the row settled.

Today a settle after a zero reap books the lease's cost, zero, as a settle
(`src/trusted_router/services/fastpath_settle.py:168`), and finalize writes
its records in one transaction (`typed_finalize_leased_result`, in
`src/trusted_router/storage_gcp.py`). The zero-reap path keeps or leaves out
each thing that transaction writes:

- **The generation** (`storage_gcp.py:5858`): kept, but it is not the guard. A
  generation row is eligible for deletion 30 days after its own terminal time
  (`scripts/deploy/migrate_generation_records.sh:30`), while the authorization
  row's retention waits for any unfinished sibling intent
  (`src/trusted_router/storage_gcp_settle_outbox.py:157`), so the row can
  outlive its generation, and a guard on the generation's absence would let a
  late settle write the records again. The guard is the authorization row,
  which every later settle reads: step 4 adds `finalized_generation_id` to its
  typed columns (`src/trusted_router/storage_gcp_request_records.py:39`),
  beside the payload's copy. No refund or uncharged reap passes a generation
  (`src/trusted_router/routes/internal/gateway.py:4933`,
  `src/trusted_router/storage_gcp_authorize.py:1782`), so a zero reap's row
  names none until a settle's records are written, under that guard.
- **The activity row** (`storage_gcp.py:5861`): kept, so the request shows in
  activity and its charts, as today, which a test pins
  (`tests/test_fastpath_streams_terminals.py:397`).
- **The settle's benchmark sample** (`storage_gcp.py:5864`): kept. Today's
  settle passes no reap outcome (`fastpath_settle.py:188`), so finalize
  enqueues its sample (`storage_gcp.py:5812`). A refund that records the zero
  reap enqueues its own sample on the route, as any refund there does
  (`src/trusted_router/routes/internal/gateway.py:6043`), and none through
  the drain (`src/trusted_router/services/settle_outbox_apply.py:539`); a
  refund after the row settled writes none. So a request with both terminals
  has the refund's sample only if the refund came first, inline.
- **The generation's facts on the row**
  (`src/trusted_router/storage_models.py:1073`): kept. `record_finalization`
  puts the generation's id, model, provider, region, token counts and request
  id on the row, and the billing outcome route returns that id even for a
  refund (`src/trusted_router/routes/activity.py:77`). A settle writes them in
  its guarded update, whether it or another made the mark. The row's outcome,
  cost and usage type stay the refund's; every writer of a zero reap's refund
  records credits, as the reaper does
  (`src/trusted_router/storage_gcp_authorize.py:1877`).
- **The pending intent's done-mark** (`storage_gcp.py:5874`): kept, in the same
  transaction, so a retried intent finds the row's `finalized_generation_id`
  set and writes nothing more; the drain marks its own row afterwards, as
  today.
- **The settled update** (`storage_gcp.py:5846`): left out. It changes only
  an open row (`src/trusted_router/storage_gcp_request_records.py:372`), and
  the outcome and cost stay the refund's.
- **The scope row's claim** (`storage_gcp.py:5848`): left out. The zero
  reap's writer claimed it, and a claim takes only an open row.
- **Key usage** (`storage_gcp.py:5867`): left out. It is booked only above
  zero cost (`storage_gcp.py:5829`), and a zero reap costs nothing.

A marked row's zero reap is no settle winner, so these writes are Python's.
Each test, the retried settle's among them, ends with exactly one zero-cost
generation, exactly one activity row, the settle's benchmark sample once, the
generation's id on the row, no key usage and the refund outcome:
`test_zero_reap_reaper_then_older_wire_settle`,
`test_zero_reap_reaper_then_async_v1_settle`,
`test_zero_reap_older_wire_settle_then_reaper`,
`test_zero_reap_async_v1_settle_then_reaper`,
`test_zero_reap_older_wire_refund_then_older_wire_settle`,
`test_zero_reap_older_wire_refund_then_async_v1_settle`,
`test_zero_reap_async_v1_refund_then_async_v1_settle`,
`test_zero_reap_async_v1_refund_then_older_wire_settle`,
`test_zero_reap_drained_refund_then_settle`,
`test_zero_reap_settle_retried_writes_one_generation_and_activity_row`,
`test_zero_reap_settle_books_no_key_usage`, and
`test_heartbeat_committed_forward_failed_reaps_as_zero`: a heartbeat is
committed to the row, its forward to the owner fails, a hand-off carries no
snapshot and the auditor reaps with sequence zero; the row records a refund,
and a settle after it adds its records. And
`test_zero_reap_settle_replayed_after_its_generation_is_deleted`: a sibling
intent keeps the authorization row while its generation row is deleted, and a
settle replayed then, on either wire and in the drain, writes nothing.

When a zero-reap settle commits while a pending settle intent exists, the
recording transaction reads that intent and derives the recorded generation,
activity row and benchmark from the pending intent's current validated body,
keeping permission to mark an unleased intent done separate from choosing the
generation. That latest-delivery guarantee ends once recording commits
(first-writer finality, `docs/design/durable-settle-outbox.md`): a later
refresh that updates an expired pending intent after recording has already
committed still leaves the committed generation intact, and the drain clears
the superseded outbox row even though it temporarily remained pending. A
malformed `async-v1` settle intent cannot be reconstructed automatically; once
the drain marks it dead, matching retries fail closed and the memory handoff
drops a queued duplicate with a warning log naming the intent id, so operator
repair is required before records can be written. A marked row is the exception:
an intent of one was left by an older process, and a settle writes its own
records past one that is dead, done or not the row's.

A write made once needs a guard that lasts as long as what it guards can still
arrive. The design's other such writes have one:

- A claim only if open, by the auditor or by Python, reads the authorization
  row, and the auditor's follow-ups ride that claim. Once the row is gone, a
  settle finds no row, as today, and a pack worked again finds it missing and
  quarantines it for a person, so neither writes twice. A pack is worked again
  only until it is marked done, and a backlog pages (§4.6).
- A drain-log row, the raise its first row makes, and a lease's stored winner
  last as long as their lease, which outlives every open row that names it
  (§4.1). A settle that finds its row settled is answered from the row, as
  today (`src/trusted_router/routes/internal/gateway.py:4450`), and appends
  nothing.
- A pack's done mark is on the pack, and goes with it.
- A quarantine is skipped by what the authorization row says, not by the table,
  and a pack that is worked again clears an entry in the transaction that
  settles its row, or that finds it settled as the lease says.
- A key's follow-up row is fenced by its claim id, and a workspace's row, which
  keys the refill, is never deleted (§4.5).

The other outcomes a writer records need no mark, since no later writer reads
how they were recorded:

- A snapshot reap: every writer that records it, the reaper, a late settle or
  refund on either wire, and either drain, writes it from the answer's
  snapshot, never the row, so every order ends with the same rows.
- A release, or a refund the lease decided: the refund outcome with no
  generation, from whichever writer comes first; a settle after it finds the
  row settled and answers the refund.
- A settle the auditor writes: a refund of a marked row whose settle won
  writes nothing. Once the auditor has written the row it answers the settle's
  outcome, and until then a retry in `sync` mode and pending on the older wire
  (§4.2).

A hold whose owner crashed before logging it has no winner, and reads as
released only from its closed lease's row (§3). From step 4 that row outlives
every open row of the lease (§4.1), so such a row records a refund whenever
the reaper reaches it, however late.

**Rolling back step 4.** Its way back goes writers first, and a request in
flight keeps every record step 4 wrote for it. Step 4's first router release
carries only readers: the zero-reap settle handlers, a settle after the mark
on either wire and in the drain, and the `async-v1` settle's times field.
The way back never goes past that release, as step 8's never takes the status
reads. Each step 4 behaviour a rollback could undo for a request in flight:

- **The zero-reap settle handlers:** kept. Without them, today's code returns
  at a settled row (`src/trusted_router/routes/internal/gateway.py:4450`,
  `src/trusted_router/services/settle_outbox_apply.py:517`), so a settle
  delayed past the rollback would get the refund, and its generation,
  activity row and sample would never be written. A later release may delete
  them only once the zero-reap gate, below, finds no marked row.
- **The mark's writers:** not kept. The reaper, a settle first, both refund
  wires and the refund drain go back together, before any Go release. A zero
  reap recorded after that has no mark and is finished as today: a settle at
  the lease's cost, zero, with its records (`fastpath_settle.py:168`), or a
  refund left undecided (§3). No row step 4 wrote changes.
- **Snapshot reaps written from the answer's snapshot:** not kept. A row
  written so is final, and a late terminal after it answers the reap under
  today's code as under step 4's. A row not yet reaped gets today's reaper,
  which reads the row's heartbeat, with today's risk (above).
- **The owner's full heartbeats, and the snapshot with its sequence on the
  answers (Go):** kept while the reaper reads them, since the reaper goes back
  before any Go release. The reaper reads an answer with no sequence as
  undecided, never as a zero reap, so a Go release rolled back first leaves
  rows open, never refunded. Python still writes the row's heartbeat in step
  4 (§5.2), so today's reaper has what it reads.
- **The router sending the heartbeat fields:** not kept. Once the reaper is
  back, nothing reads them. Rolling forward again repeats the wait for older
  streams before the reaper changes.
- **`lease_id`, written at the edge and in Python's leased admission (an
  unleased authorize names no lease):** not kept,
  and gone only after the reaper. A row admitted after that names no lease,
  so its lease retires at its close and its key by the 55-hour rule, as
  today. A row admitted before keeps its id, and the columns, indexes and
  sweep stay, so its lease and key stay with it. Rolling forward again
  repeats the wait for old writers and the final backfill.
- **Retention started by a writer with no intent:** not kept. It only
  deletes, so a row finished after the rollback is kept, as today, never
  lost.
- **The times field:** kept, and never deleted. Today's parse refuses a body
  with any other key, at its top (`async_settle_handler.py:101`) or in its
  envelope (`src/trusted_router/billing_snapshot.py:80`), so an `async-v1`
  settle stating its times would be refused.
- **The retirement guards:** kept, in Go's first step 4 release, which the
  way back never goes past: the close's check (`close.go:119`), the last
  pack's (`close.go:324`), the sweep, and the workspace check
  (`workspace.go:217`). Without them a lease is retired, and its row deleted
  days later, while a row admitted before the rollback still needs its
  answer.
- **The columns, their indexes, the backfill and the key rule:** stay, as step
  4's way back says, and so do `zero_reap_at` and the typed
  `finalized_generation_id`, which the kept handlers read.

The zero-reap gate runs this query, which asks the null-filtered index, an
index of zero reaps and nothing else, for one entry, and passes when it
returns no row:

```sql
SELECT authorization_id
FROM
tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_zero_reap}
WHERE zero_reap_at IS NOT NULL
LIMIT 1
```

A mark expires with its row. The table's deletion policy makes a settled row
eligible for deletion 30 days after its terminal time
(`scripts/deploy/migrate_request_retention.sh:81`), and every writer of a
zero reap starts that time, or its intent's completion does. Spanner deletes
it in the background, typically within about 72 hours more, and a settle
still finds it until then, so the gate waits for the row to be gone, not for
a date. A settle after that finds no row, today as after step 4. A marked row
whose retention never starts keeps the handlers, which is safe, and the gate
names it.

The rollback tests:
`test_rollback_zero_reap_refund_then_delayed_older_wire_settle`,
`test_rollback_zero_reap_refund_then_delayed_async_v1_settle` and
`test_rollback_zero_reap_refund_then_delayed_drained_settle`, in which a
zero-reap refund writes the mark, the writers go back to the readers' release,
a permitted rollback, and the delayed settle then writes exactly one
generation and one activity row at no cost, with the refund outcome and no key
usage; `test_native_zero_reap_commit_timestamp_index_and_settle_transaction`,
which verifies null-filtered index membership on the emulator (verifying the
zero-reap gate query's execution plan against
`tr_gateway_authorization_by_zero_reap` is a manual step in the rollout, as
the emulator exposes no optimizer query plan);
`test_reaper_reads_an_answer_without_a_sequence_as_undecided`; and, in
Go, `TestRollbackThenCloseKeepsALeaseAnOpenRowNames`,
`TestRollbackThenLastPackDoneKeepsALeaseAnOpenRowNames` and
`TestRollbackThenWorkspaceShutdownWaitsForAnOpenRow`: an open row names a
lease, Go goes back to its first step 4 release, and then the lease closes,
its last pack is marked done and the workspace is shut down; the lease stays
unretired and the workspace not done until the row settles, and then the
sweep retires the lease.

Three TLA+ specs pass in CI before the code, each small enough to check on its
own. `RecordHandover` models who records the request's outcome: retries,
refunds, reaps, the drain, the reaper and the auditor's write, and a crash at
each step. It must model a marked settle as §4.2 has it: no intent, two bodies
of one settle on either wire, a refund's intent, the owner out of reach while
the drain log takes a row, and that owner, still alive, adopting the row at a
renewal round, before or after another body reaches it. It must model an owner
that crashes after admitting a hold it never logged, so that the hold has no
winner and the lease closes, with the reaper reaching the row arbitrarily late,
and a settle before or after a zero reap, a refund first among them, its
records written once. Every charge the lease made, for a settle or a reap, is
recorded and counted on its key exactly once (or never, as today, on a key
since deleted); a refund or a release is neither; and every request ends with
its outcome recorded. `SettleAnswers` models what the gateway is told: every
answer the lease's decision or a retry, the edge's owner-only settle beside
Python's, a settle answered finished only as the lease's winner and with the
winner's facts, only a refund told it is kept, and the gateway's copy held
until it has a final answer, which it has at last, a retry or a passed-through
request on a wire that refused the settle ending in the error before it asks
the lease, a 404 for rows retention deleted ending only a terminal whose
request was recorded. `WinnerRepair` models how a won settle comes to be
written: a winner that waits for its record, its pack not done and its lease
kept by its open row, until the stager has it, also after a person published it
again from the archive, two auditor nodes working one pack at
once, and the lease retired only by the sweep, once no open row names it, a
backfilled row included, and a row the edge inserts late fenced by the lease's
retirement; and a winner whose rows retention deleted before a pack worked
again reached them, or whose record does not match its row, quarantined for a
person.

### 4.5 What follows a settle

A marked settle writes no intent (§4.2), so the refill request cannot ride
one. A row per settle would also bring back a commit per request and swamp
today's refill drain, which claims and resolves one row at a time. So the
follow-ups are per workspace and per key:

- In the transaction that writes a batch's records, the auditor upserts the
  follow-ups for the marked settles that transaction moved from open to settled,
  so a redelivered record adds nothing. It reads no setting. Each workspace gets
  one row, which asks for a milestone, and for a refill check if one of the
  batch's settles charged, as today, and carries the latest settle's model,
  provider and time, until its milestone is recorded. The time is when its request
  was let in, as an async settle's milestones take it today. Each key whose usage the
  batch booked gets one row per window instance it booked into, keyed by the
  window and its start, under its workspace, with the key's total in that
  instance after the batch, or the most that it has been, for its budget check.
  The total is over all of the key's shards, which the transaction reads and
  locks before it books, in one order, so two batches of one key cannot each
  miss the other's. A shard that Python has turned to the next window, its clock
  a moment ahead, has lost what it had of this one, so the batch's usage is
  booked in the next window then, and not in one whose total would be short.
  That holds for clocks less than a minute apart, and they are milliseconds
  apart: a start further ahead than that is no clock's, and is not followed.
- Every row has a fixed size. An upsert bumps the row's generation, keeps the
  earliest due time, and keeps a worker's claim. A workspace's row keeps the
  generation of the latest batch that charged until that generation's refill
  check is made, and the latest settle's time until its milestone is recorded.
  No row is deleted when its checks are made: it finishes in place, so a
  generation only grows. A key's row goes forty days after its window instance
  began, by a deletion policy, when nothing can book into that instance any
  more, and never while its check is still to be made. A key has more than one
  pending row per window only while the drain has not reached it, one more each
  time a window turns, and a drain that falls behind pages. A batch's size
  counts the workspace's row and one row per key and window instance it booked,
  as it counts the records' tables (§4.4).
- The control plane's follow-up drain claims one row at a time, of those whose turn
  has come the one that could have been claimed for longest first, just before it
  makes its check, and ends it at once. So a check that takes long, or fails, or whose worker stops, is in
  no other's way: every process that runs the drain goes on with the others, and one
  whose claim ran out goes behind those that have been due since before that, as
  does one whose claim the store refuses a process, in that process's own order.
  A claim is an id
  written on the row, 16 random bytes, new on every claim and never reused, and
  when the claim runs out, five minutes later, after which the next claim takes it
  with a new id. A claimed row keeps its due time, and so its lateness. An email is
  sent only under a claim that nobody has taken since, so if the store were so slow
  that another worker took each claim over before its email, none would go: that
  is told of as late, every hour, and the email goes once the store is itself again.
  (What this section tells of every hour is told of by each pass of a process for as
  long as the store cannot take that it was: rather too often than not at all.)
  The drain reads the current settings and decides: the refill check and the
  milestone for a workspace's row, the budget check for a key's. It reads a
  balance with every charge of those settles booked, which their lease's books
  have before their records are written. It ends a row's check only if the row
  still carries its claim id; one whose generation moved while claimed is due at
  once, so a batch that lands during a check is checked again. A stalled worker
  finds another claim id or none, and writes nothing of the row's. A workspace's
  refill check is made before its milestone, so that no milestone is in its way.
  The drain never runs after a refund or a reap, which ask for nothing.
- Today's refill check, its milestones and its budget check are never made for a
  marked row, whatever the settings say by then: after a rollback (§4.1) a
  gateway's late copy of a settle finds its row settled and is answered as today,
  and asks for nothing that the drain has done.
- The refill check is today's own (`maybe_charge_after_settle`), and by today's
  rule: it pays if the balance is below the level that the workspace is refilled
  at, as the transaction that claims the payment reads it, and no payment is
  under way. A payment that leaves the balance below that level is therefore
  followed by another at the next check, whoever makes either: two settles
  booked before either's check can be two payments, as they can today. What the
  drain changes is how many checks there are: one for all the settles that a row
  has asked for when it is claimed, where today makes one a settle. So it never
  pays more often than today's checks would, and can pay less: a refill is more
  than the level, so one leaves the balance below it only if that was below
  zero, and the next check is then the next settle's that charges.
- Its Stripe key is the workspace and the generation of the last batch that
  charged, which is never reused. A retry of the check, or a later claim of it
  after a crash, has the same key, and so does a worker that stalled and lost
  the row, so that one check pays once at the most; a later batch's check has
  another. A worker that stalled, and then makes a check that another has made
  and found nothing to pay for, pays if the balance has gone below the level
  since. That is right: the rule is of the balance as the payment is claimed,
  and the next charged settle's check would pay the same. A failed attempt still
  waits out today's five minutes. A check that finds an earlier one's payment
  unanswered sends that one again, under its key, and the drain then makes its
  own check again, whether that one went through or was declined. Today's checks
  take such an answer for their own, and still do.
- A process that stops for a day between its claim of a payment and the send,
  and then goes on, could send one whose key Stripe has forgotten, as today's
  checks can. This design leaves it at that.
- A check that cannot be made is put off, with today's refill drain's waits, and
  is never given up: one that has waited for half an hour pages, every hour,
  until it is made. A workspace's refill check and its milestone finish on their
  own: one that was made is not made again because the other could not be. So do
  the keys' checks.
- A budget check reads the total its row carries for its window instance, not
  the key's current window, so a batch that crosses a daily threshold just
  before midnight still alerts after it, even when another batch books the next
  day before the drain claims either. Its email is sent before the row is marked
  as told, so a crash in between sends it twice and never not at all, and a row
  once told asks for no more checks. Just before it is sent the worker looks
  that the row is still its own and that nobody was told of it, and once it is
  the row is marked at once. An email that was not sent is sent again five minutes
  later, or with the next batch that books into the same window instance if that is
  sooner, unless the owner's address is one that no mail can have, or one that we
  send nothing to since mail to it bounced or was complained of. The worker looks at
  that list only once an email was not sent, and an address that is on it ends the
  check, as it does today. One that was blocked and let in again before the worker
  looked, or while a send that failed otherwise waits for its next try, gets the
  email then, which is as true as it was: unlike today's it does not say that the key
  still works, which can have been disabled or have ended since. The email service
  looks at the list at the start of each send, as it does for every email. Each
  window instance has an email of its own, where today's path tells of all that a
  settle crossed in one.
- A key can have settles of both kinds in one window, and today's path tells of
  it too. The row is where both write that the owner was told: today's path does
  once its email is sent, and only then, as the marker that it writes on the key
  beforehand says that it went to send and not that it did. It names the window
  that the usage it read was summed for, by one reading of the clock. (As today,
  the usage of a shard that a process with a clock a moment ahead has turned to
  the next day counts in that sum too, which can only tell too early.) The drain
  marks the key as well, so that today's path does not tell again, with no
  window moved back to an older one. A lost email is what this must not have. A
  second one is possible, and allowed: when two processes send or mark in the
  same moment, when a process stops between an email and its mark or the mark
  cannot be written, when the sender takes an email and its answer is lost, when a
  worker stops between that last look at its row and the
  send until another has made the check, once for each window that today's path told of before
  `TR_FASTPATH_SETTLE_FOLLOWUPS` was on, and at midnight, as today, when a
  process whose clock is a moment behind tells of the day that has ended, and marks
  it, after another has told of the next one.

The drain is `services/settle_followup_drain.py`, over the rows of
`tr_settle_followup`, in every process that owns the payments and the email,
every five seconds. They all look at the same rows, so each waits its own turn
for one, up to six seconds from when it could be claimed; as they look at
different moments, most often one alone goes for it.
`TR_FASTPATH_SETTLE_FOLLOWUPS` switches it on, and the settings refuse a mark
without it.

Python makes no refill check, sends no budget email and records no milestone
of its own for a marked settle: the follow-up drain does all three, after the
records are booked, as today's settle does them after its own booking. A
budget email then follows the records, a moment later than today, and a
settle Go answers later drops none of them. Step 8 marks nothing until the
follow-up drain does all three, and its tests cover both wires, both orders
of the auditor's batch and the drain's claim, a single request that crosses a
budget threshold, whose records commit after its answer, with no request
after it, a threshold crossed just before a window ends, batches on both sides of
midnight before the drain's first claim, two refills a generation apart, checks of
both paths in either order, a generation that
moves while a payment is pending, a refill outcome that is
retried, a settle that costs nothing, and a stalled worker, which neither pays
a second time for one check nor finishes a row that another has claimed.

No fence in this design is a generation or version on a row that can be deleted
and written again. A key's follow-up row goes only when its window instance
takes no more usage. Leases, their packs and their drain-log rows
are keyed by a lease id of 16 random bytes
(`fastpath/internal/store/ids.go`), and an authorization by an id that holds
its lease's, so none is written again once gone.

### 4.6 What a customer can notice

A request's record and its key's usage appear when the auditor's batch
commits, not with the settle. Until then a billing lookup says pending,
`/v1/generation` says not found, as it does for `async-v1` today, and a key's
spending limit does not see the request. The other reads of a key's usage or
of activity lag the same way: `/v1/key`, `/v1/keys`, the authorized apps,
`/v1/activity` and its charts, and MCP's generation lookup. A key's usage
lands in the window its record is booked in, so a request settled just
before a window ends can count in the next one, as an `async-v1` settle can
today. Resharding a key's usage to fewer shards, which waits for the key's open
reservations, waits for the auditor too; to more it does not wait, and usage for
a shard that has no row yet goes on shard 0. A marked settle sends no metadata
broadcast and feeds no routing observation, as no leased settle does today
(§3).

`/v1/settlements` reads only an `async-v1` intent today, and a marked settle
writes none. From step 8 it reads a marked request too: while its row is
open, it asks the lease read-only, the owner first and then the stored
winner, since today's read-only disposition asks no owner (§3); once the row
is settled, the row. A settle that won is finished, with the lease's cost,
created at the row's time. When it finished is the row's time and what its
generation says elapsed, as the record has it, so it is null until the row is
written. A front door from before the question refuses it, which reads as pending
and does not count against it. The read asks the owner
what it decided (`/owner/decided`), which decides nothing, and an owner not
reached by it is no evidence against the owner or its lease, as a terminal's is.
An owner that cannot answer, after a crash, or one of a release that has no such
read, leaves the stored winner, which the auditor fills from the owner's log
within its commit interval. A marked request whose row is open and whose lease
has not decided, or cannot be read, is pending with no cost, not not found, even
if no settle came for it, which nothing here could tell. So a settle answered
finished reads at worst as pending, for the auditor's lag after an owner
crash, which pages past two minutes, and never as not found or another
outcome; a test reads it before the auditor's first commit. A settle with no
`async-v1` intent has its row read for the mark each time, also while nothing is
marked. Nobody but a row's owner is told that it is there, whether or not it can be
read: for anyone else the answer is the same 404 as for a row that is not, after
as many reads, since the answer counts them. So a settle's row is read also where
its intent is another workspace's. A refund's status keeps today's answers. The
gateway's recovery read (`/internal/gateway/authorizations/{id}/disposition`)
asks the lease the same way, so it answers finished, not `intent_durable`, for a
settle that won.

Step 7 measures how soon a record is ready to write, and step 8's first
size, a tenth (§8), how soon a marked settle's pack has its work done
(`work_done_at`, which waits for every winner of the pack, so a late winner
makes its pack's settles late too; the comparer in
`fastpath/internal/auditor/compare.go` times each from its publish). Neither goes on unless 99% are under 30
seconds. Past two minutes pages.

## 5. Stage B: Go answers

### 5.1 Settles

The load balancer sends the gateway's settle path, the unversioned
`/internal/gateway/settle`, to the edge with a route timeout of its own, as
authorize has, set from the router's settle deadline rather than Cloud Run's.
`/v1/internal/gateway/settle`, which our probes call, stays on Python
(decision 12). The split is between today's `control_terminal_c1` and the
edge, never the multi-region backend authorize falls back to, since only some
regions accept `async-v1`. The deploy watchdog, which finds the probes' route
and its region, and the URL map script, which refuses a split terminal rule
today, learn the split before the route changes.

A stopping node finishes what it has in flight within the route timeout. The
server's own `Stopping`, which starts after the hand-off, grows past that
timeout and no further. A failing process skips the hand-off, so its failure
exit stays past `Stopping` and its drain, and under the startup test's cap
(the warm and start stalls and the failure exit under four minutes). The
unit's stop timeout and the balancer's draining grow past the live window, the
hand-off, `Stopping` and the drain. Running nodes ignore a changed startup
script, so step 10 replaces them under new names.

The edge answers a marked `async-v1` settle that has a live ticket and that
the lease says won. It passes everything else through, unchanged: refunds, the
older wire, an expired ticket, a lease that cannot confirm, anything it cannot
decide. Passing through is always safe (§1). Go answers no billing error of
its own (it answers 400 for a request it cannot read and 502 for an upstream
it cannot reach, as today), and never writes the drain log: that is Python's,
so one settle is never there twice. So the edge settles through an owner-only
call: it publishes the full record and asks the owner, and an owner it cannot
reach, or a past cutoff, passes through. Today's `FrontDoor.Settle` appends to
the drain log then, so it is not the edge's call. The edge reads no intent
table: a marked settle has none (§4.2), and a refund's intent meets a settle
at the lease, as today. An `async-v1` settle carries no boot header, so the
edge reads a settle's body without one. A settlement mode header that
`Connection` lists is a hop's and reads as absent, as the boot header does, so
Go and Python never read different modes.

It reads the row by its key and trusts what Python trusts, no more. Nothing is
added to what the gateway sends. Every check Python makes on that wire is
ported: the ticket against the row, eligibility (the billing exclusions and
the route's decision; the ticket's `async_eligible` guards only the intent
table, §4.2), usage, snapshot hash and charge. The gateway's evaluator is
copied in, with the golden vectors that hold it to Python's. So is the full
record, with the provider's name from the routing snapshot; a settle whose
snapshot has expired, or whose endpoint has retired, passes through. Things
the edge does not have today come first: the keys that verify tickets,
current and next, and a retired one kept five minutes past the policy's cache
and the clock skew, since the edge answers only a live ticket, which lives
five minutes, with the epoch, journal region, issuer and audience Python
checks; the
switches that turn `async-v1` off; the route's decision, which the policy
publisher today drops when hosted decide is off, a tie step 10 removes; and
the workspaces it answers for. All are in the edge policy the router signs.
Its parser refuses a field it does not know, so every node reads the new
fields before the router publishes them. Python, which verifies a retried
ticket in either mode, learns a set too (`TR_ASYNC_SETTLE_TICKET_PUBLIC_KEYS`, the
gateway's own setting and text, beside the key it signs with). It has the next key
in every router before one signs with it, and keeps a retired key 55 hours
after it last signed. That is more than it needs: the gateway sends an
`async-v1` body only within its request's own retry budget, 28 seconds
(`qcp:enclave-go/internal/trustedrouter/settlement_retry.go:13`), and its queue
and bucket replay only the older wire's body, frozen with no ticket and no
mode header (`qcp:enclave-go/internal/trustedrouter/frozen_terminal.go`).
The rotation keeps the list (`docs/runbooks/fastpath-key-rotation.md`). Until
it answers, the edge does all this beside Python, and compares it with the
record Python published.

Coverage is then whatever share of settles carry a live ticket. Step 1 counts
that, and why the rest do not, before anything is built.

### 5.2 Heartbeats

The owner already logs every heartbeat before it is answered. Three changes
make the row's copy unnecessary. The first and the third come in step 4, since
a reap's records need them (§4.4); the second in step 9.

1. The log carries what the row does: every token count and the endpoint, on
   every heartbeat, and a forced exit's hand-off carries them too (today the
   owner's snapshot and its hand-off carry the tokens alone). Go reads the new
   fields in one release and logs them in the next; then the router sends
   them, still writing the row. None is rolled back past the one after it.
2. The owner enforces what the row's transaction does: sequence and replay,
   counts never falling, the endpoint fixed by the first heartbeat, which must
   be sequence 1, as the row's statement has it, and the first heartbeat's
   own rules. Pricing, the token budget and the prompt's overrun of its
   estimate stay in Python's pure functions, then are ported with golden
   vectors and the catalog's provider and model they read, with its fallback
   that reads them from the endpoint's id.
3. The owner, the auditor, the stored winner and the lease's record keep the
   last snapshot through a reap, so the lease's terminal and disposition
   answers carry it, after the lease is retired too, and Python writes the
   reap's records from it, never from the row. Whether a reap has a snapshot
   is read from the answer, by its owner sequence (§4.4). The auditor's zero
   reap of a hold no heartbeat reached has none, sequence zero: the reaper
   records it as a refund (step 4), and a settle that arrives before or after
   it, or after a refund that recorded it, adds its own records at no cost,
   its generation and activity row among them (§4.4).

A second mark, set at admission and only beside the first, says a stream's
heartbeats live in the lease. The reaper asks the lease about a row with
either. Python stops writing for those streams first. Since heartbeats no
longer push the reservation's expiry, such a stream's reservation expires past
the longest stream from admission. Readers of the row's heartbeat fields, the
lookup by the gateway's request id among them, read the lease's or say they
lag. Then the edge checks and prices them beside Python, and once that
matches, answers, reading the row once per stream on each node that serves
it, into a cache bounded in size and by the stream's end of life. A boot it
cannot check passes through. A node passes a heartbeat through, and forgets
the row, whenever the owner answers that the stream is finished or asks it to
retry. The edge hashes a heartbeat as Python does, over its canonical JSON
with absent fields dropped, held by golden vectors, so a retry that crosses
between them is never stale. Python's answer says whether a refusal was its
own check or the owner's, in a header the gateway ignores, so the edge's
verdict can be compared with Python's own. Which workspaces the edge answers
heartbeats for is in the signed edge policy, as for settles: every node reads
the field before the router publishes it. The unversioned heartbeat path gets
a route timeout of its own, set from Python's heartbeat deadline, as
unversioned settles do (§5.1); the edge backend's default would cut a slow
one, while `/v1/internal/gateway/heartbeat` stays on the plain terminal rule.
The edge's heartbeat
path ports the boot header check, the heartbeat switch Python reads, and the
trace header Python passes on. A stream keeps its marks to the end, so no
switch moves a live one. An owner that moves ends its streams no more often
than today.

Every GCP gateway rollout (`qcp:.github/workflows/deploy-enclave-gcp.yml`)
runs `qcp:tools/verify-region-before-dns.sh`, whose streaming canary is
checked by `qcp:tools/verify-stage-d-stream.py` and which, when the template
turns heartbeats on, reads the row's heartbeat through the router's lookup by
gateway request id (`stage_d_evidence_state`, `qcp:tools/stage-d-gate-lib.sh`).
`synthetic/cli.py --expect-stage-d` reads it every few minutes.
Their workspaces are never marked, and must not be: the gate waits 60 seconds
for the row to read settled (`qcp:tools/verify-region-before-dns.sh:298`,
`qcp:tools/stage-d-gate-lib.sh:88`), the lookup returns the row's own flag
(`src/trusted_router/routes/internal/gateway.py:1059`), and a marked row reads
settled only once the auditor's batch commits. Both are off the fast path
today, so never leased and never marked: the enabler leaves out the workspaces
of the synthetic monitor's key and the Stage D probe's key
(`src/trusted_router/fastpath_enabler.py:134`,
`scripts/deploy/fastpath_enabler_job.sh:152`). The rollout's canary uses a key
in the Stage D probe's workspace
(`qcp:.github/workflows/deploy-enclave-gcp.yml:730`), or the monitor's key when
that is unset (`qcp:tools/stage-d-gate-lib.sh:18`), and the gate fails a
probe-key canary whose row is not `local_typed` (line 92), so a leased one
would fail it today too. From step 8, the first step that could send either
workspace's settles to the auditor, a test holds that no workspace the enabler
leaves out as a probe's, the monitor's or excluded (`fastpath_enabler.py:559`
to `:572`) is on any of the edge policy's workspace lists: the marks (steps 8
and 12) and Go's settles and heartbeats (steps 10, 11, 13 and 14). A percent
names no workspace, so while any settle is marked the settings refuse a pilot
that covers a probe's workspace or an excluded one, and no lease admits one. The
exclude list is what holds a probe out, so a probe's key moves to another
workspace only once the list names that one too, on every serving revision of
every router, and two minutes after the last of them, since an edge keeps the
policy it has until it expires by the edge's own clock, 60 seconds after it was
issued by the router's: the second minute is far more than the two can differ by
for the edge to take a policy at all. The enabler, which finds
the workspace by the key, turns it off at a later run and may hold that back.

## 6. Stage C: no row

A separate design, with its own spec, reviewed before any of it is built.
[`fast-admission-records.md`](fast-admission-records.md) says what the rows
guard today (section 2) and what such a design has to settle (section 6). It
has to answer:

- one authorization id, and how a terminal finds its lease, bound to the
  request and its boot;
- what guards exactly-once when there is no row to claim;
- where the admission's facts live: the boot, tags, region, requested model;
- every reader of the rows: disposition, evidence, settlement status, billing
  lookups by request id, replay, the reaper;
- requests that end up on Python anyway, which must never be a 404;
- which retry keys are the client's (decision 5).

It starts when stage B has answered every workspace it can for 30 days.

## 7. The gateway

Stage A needs one gateway release, the safer copy, before any workspace is
marked: a marked settle writes no intent (§4.2), so until the lease decides
the gateway's copy is the only one. The second release makes things better:

- **A safer copy (decision 2).** A settle that fails once goes to the
  gateway's bucket, not after six tries. So does one in flight at shutdown,
  and the kinds that are not queued today. A settle whose outcome is unknown
  is never followed by a refund. `async-v1` settles state their times, once
  the router accepts the field.
- **`/v1/messages` (decision 9).** It asks for a ticket on that route too
  (`fast-admission-messages.md`). The router gives one once the route is
  switched on.

Decision 2 needs the first before any workspace is marked; step 8 waits for
it (step 5).

## 8. Steps

| # | Step | Where | Way back |
|---|---|---|---|
| 1 | Count leased settles by wire, and why one has no ticket; count settles by shape signature and heartbeats by verdict, each minute (§8.1) | router, Go | - |
| 2 | A drain-log refund whose hold row had no boot binding no longer holds up its batch; its record keeps none | Go | the pin, once no such batch is pending |
| 3 | `RecordHandover`, `SettleAnswers` and `WinnerRepair` | proofs | - |
| 4 | The reaper asks the lease about every leased row, and it and a late terminal record what the lease decided when it ended the hold uncharged or with a snapshot, heartbeats in full on the log and the hand-off, and a reap's snapshot kept and carried on the terminal and disposition answers with its owner sequence, readers first, then the owner, then the router (§5.2, items 1 and 3); a zero reap told by that sequence, and a snapshot reap's records written from the answer's snapshot, never the row, once no open stream was admitted before the router sent the fields; a settle around a zero reap adds its records at no cost, its generation and activity row in one transaction and once, in any order, through the zero-reap mark, `zero_reap_at` and its null-filtered index, which every writer of a zero reap's refund stores, the refund wires and the refund drain included (§4.4); a settle that won with no intent is left, as today (§4.4); a writer with no intent starts both rows' retention; the router accepts times. First, every leased row keeps its lease's id, written by the edge and by Python, a plain column with one index on it and `settled`, the lease table's index by state and retirement, and each lease's floor, which the census sets and a leased insert reads, no column derived; a lease is retired only when no open row names it, at the auditor's close, at its last pack's mark or by the auditor's retirement sweep, and the workspace shutdown check counts a lease a row keeps; the key rotation runbook retires a key only when no open leased row was admitted before it last sealed; and the backfill of open rows admitted before the column, run once no old writer is left, which must write nothing admitted after that check before the reaper changes (§4.1) | DDL, then router (readers only: the zero-reap settle handlers, on both wires and in the drain, and the times field), then Go (readers of the new heartbeat fields and answers, and the retirement guards: the close's and the last pack's checks, the sweep and the workspace check), then Go (the owner writes them; the edge writes `lease_id`), then router (sends the fields; Python's leased admission writes `lease_id`, and an unleased authorize names no lease), then the wait for old writers, the final backfill and the wait for older streams, then router (the reaper and the mark's writers) | revert the reaper and the mark's writers, before any Go release; each Go and router release to the one before it, never further, and never past the router's readers' release or Go's first release: the router's zero-reap settle handlers go only by a later release, once the zero-reap gate finds no marked row, its times field stays, and Go's retirement guards stay (§4.4); the columns, sweep and backfill stay |
| 5 | The gateway's safer copy (§7), after 4 | gateway | roll back |
| 6 | The drain log raises an authorization's allocation on its first row only, and answers an append that finds an earlier row from its winner's record once that is written; the owner's answer carries the winning record's digest; the full record's publish interval travels beside its digest, on the owner's terminal (readers first, then writers), the drain-log row and the pack (§4.3); the record topic and the stager's and archive's subscriptions keep 31 days, and the one-hour and seven-day pages on those subscriptions (§4.3); the owner's terminal and the drain log carry where a settle came from; Python's route and its drain send the full record, with its origin beside it, and the drain's service copies that setting; each wire's record carries what today's settle on that wire writes (§4.3); the mark's column and its index with `settled`, in the authorization table's own script and the edge's read-back, the origins column and §4.4's table | DDL, then Go, then router, infra | a setting |
| 7 | The auditor compares that record with Python's rows, writing none | Go | a flag |
| 7a | The prerequisites in §3: leased and `async-v1` settles check the refill once booked, lease-aware in the check and the claim; `async-v1` settles send budget emails and record milestones | router | revert |
| | **Gate: match** | | |
| 8 | **Stage A:** the auditor can write, on every node, with the envelope keys passed to it, its writes made per batch (§4.4), a winner's record waited for with its pack's other winners written (§4.3), and the follow-up rows (§4.5), whose DDL is run by hand before the change merges; the control plane drains the follow-ups, for the refill, the budget email and the milestone; the settlement status and recovery reads ask the owner, then the stored winner, then the row (§4.6); the older wire's marked settle is priced from the row's frozen facts (§4.2); the edge policy's mark list reaches every node before the router publishes it; Python verifies tickets with a key set that keeps a retired key 55 hours (§5.1); a test holds every workspace the enabler leaves out, the probes' and the rollout's among them, off every edge policy workspace list (§5.2). Then mark 10%, then all (§8: step 8 has no size of one workspace) | DDL, then Go, then router | unmark (§4.1); the status reads stay |
| 9 | The owner enforces what the row's heartbeat transaction does (§5.2, item 2), answers a check of a heartbeat without logging or keeping it, and says with its verdict on an open hold the sequence it held before, as the row's transaction now returns the row's (§8, step 12's gate) | Go, then router | revert |
| 10 | Settles reach the edge, on replaced nodes, which prices beside Python; the policy publisher stops tying the route's decision to hosted decide; the billing 5xx alert reads the edge's answers, and the 5xx gate counts the edge's own 5xx, not every balancer log; the per-source request ceiling is checked for room | Go on every node, then router (the policy's fields), then infra: new nodes, then the old ones marked retiring and removed by a second hand apply (the automated one refuses a delete), then the watchdog and URL map script, then the route (§5.1) | the route, and the policy's settle workspaces emptied |
| | **Gate: match** | | |
| 11 | **Stage B:** Go answers settles, 10%, then all (§8: step 11 has no size of one workspace) | router (the policy's workspaces) | the policy's workspaces, then the route |
| | **Gate: match** (the owner's heartbeat verdicts against the row's, from step 9; its window begins once step 11 answers all) | | |
| 12 | Both marks at admission; Python stops writing heartbeats, the same way, and says whose a refusal is; the reservation's expiry covers the longest stream; the policy's second mark list reaches every node first | Go, then router | unmark; the router's code goes back only once live second-marked streams finish, up to 2 h 20 m |
| 13 | Heartbeats reach the edge, which checks and prices them beside Python; the per-source request ceiling, applied by hand, is checked for heartbeats; the edge's heartbeat 5xx joins the billing alert and gate | Go on every node (the policy's heartbeat field), then router (the field), then deploy scripts, then the route (the unversioned heartbeat path) | the route, and the policy's heartbeat workspaces emptied |
| | **Gate: match** | | |
| 14 | Go answers heartbeats, the same way | router (the policy's workspaces) | the policy's workspaces, then the route |
| 17 | Chat and responses requests that do not stream freeze their prices, are marked and are answered by the edge, and requests with an image get a ticket (`fast-admission-not-streaming.md`). It is turned on before 15 and does not wait for 12 to 14 | Go, then router (the policy's fields) | the percent, then the release |
| 15 | `/v1/messages`, streamed or not, as step 17 has requests that do not stream (`fast-admission-messages.md`). It does not wait for 17 | Go and router in one change, the gateway beside it, then the policy's fields | the percent |
| 16 | Stage C's design | - | - |

Steps 1 to 4 and 7a can be built at once. The rest are turned on in order,
and each one's code is written, reviewed and merged ahead of its turn, off
behind its switch, while the step before it is held. Steps 8, 11, 12, 14
and 17 each have two sizes, a tenth and then all, with a half between them when the
tenth has too few requests (§8.1), and with a hundredth of their
authorizations left on the path before them as the reference (§8.1). Step 17's tenth,
and step 15's, may give its place to a quarter when it gets next to none (§8.1). None has
a size of one workspace, whose id would stand in a public file: step 8 by the
owner's choice of 2026-12-22, and the others after it. Step 8's two took a day
each. Each of the others' has a window of the standing comparison (§8.1). The
gates of steps 11 and 14 are read while the last size of the step before runs:
step 10's comparison on step 8's, and step 13's on step 12's
(`docs/runbooks/fastpath-deploy.md`, "Marking settles", "Answering settles",
"Marking heartbeats" and "Answering heartbeats"). Step 17's sizes are of the
marks; once it has the last of them, the edge answers at every workspace at once
("Requests that do not stream" there).

**Match** means the synthetic match (§8.1) passes on the releases being
gated, and then a day that counts (§8.1), in production, with no unexplained
difference:

- The requests compared start from a count the comparer does not keep, not
  from the ones both sides happen to have: the lease's own books for
  records, and what arrived for answers (§8.1, a day that counts). One
  missing when it is looked for, ten minutes or more after the window its work
  was done in, is a difference. Step 7 compares what a row says and not when it
  came, so one that came late and before that is none: how late Python's rows
  are is what the settle drain's own alerts tell
  (`infra/settle_outbox_age_alerts.tf`).
- Step 7 compares the authorization, the reservation and the generation, read
  by key. The activity and benchmark events are gone in seconds and a key's
  usage is a running total, so golden vectors from Python's own statements
  hold those. The lease's own record is stored twice, as the generation's and
  as the activity's, in one commit or two, and the pack's work is done only
  once both are: the comparer reads the first, which is the
  one an answer is taken from, and the tests of the node that writes both
  (`fastpath/internal/auditor/pending_test.go`) hold the second to it.
- Step 7 compares every settle the lease says won. The lease's pack says which
  record that is, by its digest, and what it cost; the row is the settle's only
  if it carries the envelope sealed for that winner; and the row names its
  reservation and makes its generation's id. A record chooses none of them.
  Each member a record has is held to the lease, to Python's row or to another
  of its own, but for the shard and the payload of its two events. Python writes
  the record and the rows from one settle, and the comparer prices nothing
  again. So what Python itself priced wrongly, or a settle intent that was
  changed before the drain read it, is the same in both, as it would be in the
  rows without any record, and is not the comparer's to find. A stream's frozen
  prices are the one exception, because streams are all that step 8 marks
  (§4.1), and a retry of a marked settle is priced by them, as is the edge's
  settle that step 10 compares with Python's: a stream that lacks them for any
  of its candidates is a difference. The
  day's coverage is the `window_start` of the `complete=true` lines. A window
  holds the packs whose work was done in it, so a settle the auditor has not
  committed yet, or whose pack still waits, is in none. Each window counts
  once, by the last of its `complete=true` lines: a node that takes the key
  reads the last windows again, and to add their lines up would count some
  settles twice. A difference that any of a window's lines has is one to
  explain, though a later line has it no more. The day's settles are
  therefore closed off in two steps once it has ended. First the auditor has
  committed all that the settle log took in the day, which it acknowledges only
  then, but for a lease that a gap in its records stopped, whose records it
  acknowledges without (`gap` pages): no day counts with one until that lease is
  recovered ([section 4.8 of the lease's design](fast-admission-and-batched-settlement.md)).
  Nor does it count with a record that the auditor acknowledged and did not
  apply (the alerts `a record the auditor cannot read`, `a record the auditor
  cannot apply` and `a record of a lease the store does not have`) until that
  record is read by hand and what it said is known: if it was its lease's last,
  no gap shows that it is missing.
  At some time T, a sample of `oldest_unacked_message_age` for the
  `auditor` subscription is less than the time from the day's end to T. The
  drain log has no such sample, and no length of time stands in for one: a
  settle there wins only when the auditor drains its lease, which a gap, a hold
  or a node that is down can put off. So the second step is one strong read-only
  transaction, after T, that does two things. It shows that no lease that is
  open or draining, by `tr_lease_by_state`, has a row in `tr_lease_drain`
  committed before the day's end whose authorization is in none of that lease's
  packs, both read by the lease's key. While one has, the day is not closed off
  and the read is made again later. A closed lease has none: its close refuses
  while there is one (`undecidedRows` in `fastpath/internal/store/close.go`),
  and it takes no more. And in the same transaction it lists the packs that
  wait, from `tr_lease_winners_by_work` where `work_done_at` is null. The
  windows that count run on past the day: to the one
  that read was made in, since a pack done before the read is not on the list,
  and to the last one a listed pack was done in. Each of them, from the day's
  first, has a `complete=true` line, or the day does not count. The comparer
  takes the packs to decide each authorization once, and does not check it. The
  fleet audit does (`winners`), so the day also needs a pass of it that began after
  the last of those windows ended, with `complete=true` and `faults=0`, and
  `fastpathctl audit` of any workspace turned off too long before it to be in
  it (26 hours). The age of a record is taken from
  when a front door began to publish its settle, which the winner keeps, and a
  settle that kept none is counted apart, as untimed: the 99% is of those timed,
  and needs none untimed. It is of full records alone: a short one
  (§4.3), which has nothing in it to compare or to wait for, is in `short`, and
  in `short_timed` and `short_over_30s`, which are taken off. The load
  generator's are in `short_load` too. Any other is Python's, and its settle was
  not compared: one service that has not `TR_FASTPATH_FULL_RECORD` on would keep
  a whole path out of the day, and the day look whole. So the day needs none
  (`short` the same as `short_load` in every window that counts), but for one
  whose record was too large, which the service that sent it names (`fastpath
  full record too large, sent short`; one `not made, sent short` is a fault in the
  service, and the day needs none), and begins only once every revision that
  serves has the setting on (`docs/runbooks/fastpath-deploy.md`, "Turning the
  full record on", whose last gate is two such windows in a row). A window past the
  day's end holds the next day's settles among this day's, and no line tells the
  two apart. So what there is of a thing, the settles compared and those timed, is
  counted in the windows of the twenty-four hours alone, and what is wrong, a
  settle that differs, misses a row, is untimed or is late, in every window that
  counts: one of the next day's that is late counts against this day, and none that
  is quick counts for it. The share ready in time is then 1 less
  `over_30s - short_over_30s` of them all over `timed - short_timed` of the
  twenty-four hours. Every settle has a generation, whatever it charges, so
  one that every copy has lost is a difference too. Python's rows differ from
  the record in three ways that its statements explain
  (`fastpath/testdata/leased_rows_v1.json` holds them, run by Python):
  - a leased reservation's `actual_micro` is 0, because the lease holds the
    credit, so the row is held to 0 and the record's charge to the lease's
    own books;
  - the settled authorization's payload has the row's live heartbeat columns,
    which the settle does not know: they are passed over in the row, and one
    in a record is a difference;
  - the generation has its authorization's `created_at`, in its column and its
    payload, where the record has the settle's end. It is counted apart, as
    harmless and by name, and only when both values are exactly those.
  Stages A and C write the first two as Python does, and keep the heartbeat
  columns they find. Stage A writes the authorization's `created_at` as Python
  does too: in the generation's column and payload, and in the payloads of the
  activity event and the benchmark. Which one Stage C writes is decided with it
  (step 16).
- Step 10 compares the answer, the charge and the full record for every marked
  `async-v1` settle with a live ticket. Every other settle, of a marked row or
  an unmarked one, is Python's to answer in step 10 and in step 11 alike. The
  edge counts those it passes through: by its wire, and by why if it is of the
  `async-v1` wire and has no boot header. They are not held against the
  winners in the lease's books: a settle can also reach Python past the edge,
  which says nothing of an answer that the edge would give. A marked row keeps
  its winning origin (§4.3), and what was recorded is checked as in step 7.
- Step 12's gate compares the owner's word on a heartbeat with the row's,
  for the rules the owner takes over in step 9 and no others (§5.2, item 2:
  sequence and replay, counts never falling, the endpoint, the first
  heartbeat's own). Until step 12 Python still runs the row's transaction
  and then asks the owner. A heartbeat the row refused by one of those
  rules is put to the owner as a check, which it answers and neither logs
  nor keeps. The row's transaction returns the gateway's sequence the row
  held before it, and the owner's verdict on an open hold, for a heartbeat
  or a check, says the one the owner held (step 9 adds all three). A pair is
  compared when the owner gave a verdict on an open hold and the two held
  one sequence before: both accept, and the owner's snapshot after has the
  row's counts and endpoint at that sequence, or both refuse by the same
  rule. A verdict on an open hold that does not say what the owner held, or
  says it in a form that cannot be read, is a difference too: the owner was
  asked for it. So is `invalid`, which a front door says of an envelope before
  any owner is asked, and a refusal that names no hold: the row had the
  envelope and its hold. The rest is counted by what it was and is not a
  difference:
  - a heartbeat the row refused by a rule that stays Python's (pricing,
    the token budget, the prompt's overrun): the owner is not asked;
  - a heartbeat the owner gave no verdict on: out of reach, `retry`, or
    its deadline passed, which the owner can answer after it has taken
    the snapshot. Python cannot tell a request lost from an answer lost,
    so neither is assumed;
  - a heartbeat the owner answered decided: a terminal won between the
    row's commit and the owner's turn, and the hold is gone;
  - a heartbeat the owner judged from another sequence than the row's,
    after one of the two before. A replay the owner takes of the
    heartbeat it missed brings the two back to one sequence
    (`tests/test_fastpath_heartbeat.py`), and the stream is compared
    again from the heartbeat after.
  No retry is assumed to succeed. Each stream with a heartbeat counted
  apart must end in the lease's books: by its terminal or by its reap at
  the owner's last snapshot, within its hold's end of life and fifteen
  minutes after (the owner's grace and the auditor's ten-minute drain
  allowance); or, for a hold
  its owner crashed before logging, as released from its closed lease
  alone (§4.4). The lease closes on a tick of the auditor's after its
  expiry, the longest hold's life, the grace and the skew wait, so that
  release is late only past what the auditor itself calls overdue for a
  drain: the expiry, the longest hold's life, the grace and ten minutes
  (`DrainOverdue`, `fastpath/internal/auditor/runtime.go`). One that does
  not end so is a difference. The comparison runs from
  step 9, and its window begins once step 11 answers all.
- Step 13 compares, for each heartbeat, the edge's own verdict with Python's
  before the owner is asked: the exact status and reason of a refusal, or an
  accept with its running charge, cap and clamped running total. The owner's
  own refusals (sequence, replay, counts, endpoint, a finished stream) are
  counted apart, by the header that says whose a refusal is (step 12), since
  the edge in shadow does not ask the owner.
- A difference with a harmless cause is listed by name before the day starts.
  Any other restarts it, and its case joins the synthetic match first.

### 8.1 The synthetic match

Until 2026-12-12 a gate was seven days of production traffic and a size held
a week: three gates and four steps of three sizes each, fifteen waits, 105
days. A week showed four things a day does not: the request shapes a day
happens not to send, what turns only with the calendar, what a busy hour or
a fault breaks, and, once a step has cut over, that the new writer stays
right. Each is now shown on purpose, on the releases being gated. A week
did not promise a month's busiest hour either: the faults make what such
an hour breaks, and do not show it was sustained (Load, below). The fifteen
waits came to fifteen days, and step 12's gate added none.

On 2026-12-18 they became nine, most of them spent building the step after:
step 7's gate, and two for each of steps 8, 11, 12 and 14. A step's first two
sizes share a day, and the gates of steps 11 and 14 share the last day of the
step before. What that gives up is time: a fault in the new path that neither
the corpus nor the hundredth shows reaches a tenth after some hours, where it
had a day to show itself at one workspace. No step goes from one workspace to
everyone in a day.

Since 2026-12-24 a gate or a size from step 11 on has a window in place of a
day (the standing comparison, below), and no size is one workspace (§8).

#### The corpus

A set of cases, each run through both sides of what a gate compares:
Python's rows and the auditor's record for step 7, with the follow-ups
step 7a owes each settle once it is booked; Python's and the edge's answer,
charge and record for step 10; the row transaction's verdict and the
owner's for step 12; Python's and the edge's verdict for step 13. Every case
must be equal, byte for byte where the gate compares bytes. The cases come
from three places.

1. **The schemas.** For every field a settle, a heartbeat or a record
   carries, each wire's own among them (§4.3: the older wire's app,
   metadata, client, latency and gateway request id, which `async-v1`
   refuses): present, absent, null where the schema allows it, and one
   value of each encoding its type has. Each count takes each size class:
   none, one, the cap's clamp and one either side of it, a charge over its
   hold, and the most its wire allows: 2^63 - 1 on `async-v1`, whose
   schema refuses more, and on the older wire, whose schema sets none,
   that and one past it, with Python's answer today the expected one. An
   endpoint retired or repriced between authorize and settle. `async-v1`
   with a live ticket and an expired one. Each refusal by its reason.
   What a wire refuses is a case, expected refused the same way by both
   sides: `async-v1` with no ticket. What a wire ignores is one too,
   expected as without it: a ticket on the older wire, which allows
   fields it does not name. Every two fields are crossed with each other.
   More than two are crossed in full only where one expression reads them
   together, four fields at most (a clamp and its cap; a prompt's parts
   and their total); the billing exclusions, sixteen fields that one loop
   reads one at a time, are each set alone and in pairs. The job has ten
   minutes for the whole corpus, and one that does not fit is cut by
   lowering a full crossing to pairs, never by sampling.
2. **Whole streams.** A settle's shape hides the heartbeat in the middle
   where a cap or a charge went wrong, so a stream is a case from its first
   heartbeat to its end, compared at every heartbeat. For each provider's
   way of counting cached and reasoning tokens: a stream under its
   estimate, one whose prompt overruns its estimate, one that falls back to
   a second endpoint before its first heartbeat, one whose usage arrives
   in steps, and one retried at each heartbeat.
3. **The models.** The specs list every guard of every action
   (`proofs/*.guards.toml`: 370 across `RecordHandover`, `SettleAnswers`,
   `WinnerRepair`, `TerminalOrder` and `AuditorCommit`), and for each
   which claim breaks without it. A guard that a claim rests on has to
   stand in the code too. `proofs/<Spec>.code.toml` says where, in each
   place that it stands, and names the test that fails without it; CI takes
   each out of the real code, one at a time, and sees that test fail
   (`proofs/code_guards.py`). One that no code of ours can break is listed
   with what holds it instead, and so is, in its guard table, each that no
   claim rests on: another guard implies it, it is a bound of the model, or
   it is an assumption about what is outside. So a test shows each guard at
   work in the code, where a trace of the model replayed through it would
   show that the code can go where the model does, which the tests of each
   step show already. The first gate reads `RecordHandover`,
   `WinnerRepair`, `TerminalOrder` and `AuditorCommit`, and the second
   `SettleAnswers`, whose table its step writes; the heartbeat
   gates have no spec of their own and rest on the whole streams above.
   A retry that returns to the state it left (a recorded terminal sent
   again, `SettleAnswers`) is three named cases: one, two and sixty-four
   retries.

Production checks the generator. It does not feed it, since today's
analytics keep no wire, no record of which usage fields were sent, no
retries of a terminal and no heartbeat. From step 1 two things are counted
where the requests are handled, in memory, and logged once a minute by each
process, as the edge's minute line is, so no sampling rule
(`infra/logging_sampling.tf`) thins them:

- each settle Python answers, by its **shape signature**: the wire, the
  terminal's kind, the route type, and one class for each field of the
  wire's schema, in the schema's order: not sent, null, true or false, a
  whole number's size (0; 1; 2 to 999; 1,000 to 99,999; 100,000 and
  over), or sent and anything else (a string, a list, an object, a
  fraction, as the older wire's latencies are). A wire adds what its
  handler has: the older wire, whose handler reads the row, whether the
  row was already settled and whether the endpoint is the first one
  authorized; `async-v1`, whose handler does not, the mode it came in and
  whether its snapshot has one candidate or several (the snapshot lists
  them by id, so which was authorized first is not in it);
- each heartbeat Python answers, by its verdict: accepted or a replay, on
  a leased stream or not; refused, by Python or by the owner, by the
  rule; or no owner answering.

A fact a handler does not have is left out of its signature, never
written as nothing: the last heartbeat a stream's row took is not in the
settle's signature, since `async-v1`'s handler does not read the row. It
is on step 1's other line, the leased settle's, written where its records
are, by class (0; 1; 2 to 9; 10 and over), from the row while the row
takes the stream's heartbeats. A second-marked stream's row takes none,
and a settle that wins carries no snapshot (§4.4 keeps one for a reap),
so from step 12 the lease counts the class itself, in its minute line,
before the hold is dropped: the owner when it takes the stream's settle,
and the auditor for a settle that wins from the drain log, which no
owner sees (a killed owner's, below). The edge counts both the same way
from the step in which it first reads them (10 and 13), so the counts go
on once Python no longer answers; when it answers heartbeats (step 14),
an accepted heartbeat the owner had taken before is counted as
`answered.replay` beside `answered.accepted`, as Python separates
`leased.replay` from `leased.accepted`. A signature names no endpoint, model,
key, workspace or request, no count as a number, and nothing that ties
one request's lines together: what no handler sees (a retry that never
arrived) is not in it. A signature or a verdict production counts that no
case in the corpus has is a gap: its case is added, and the gate waits
for it. A gate needs seven days of these counts, which pass while the
steps before it are built, and reads thirty once that many exist. A
signature is a class, not a request: it says the corpus has a case of
that kind, and each case's expected record comes from the case's own
numbers.

The corpus runs in CI in two halves that meet in files. Python's half is in
the suite that every pull request runs; it holds each case to the files
that Go's half reads (`fastpath/testdata/`), so a change of Python that
changes a case fails until the file is written anew, and the file starts
Go's jobs (`fastpath` and `fastpath-spanner`, by the paths of
`scripts/ci/commit_scope.py`). Those hold Go to the same files, with the
calendar's and the faults' Go tests beside them. The guards of the models
have a job that takes each out of the code (`proofs-code-guards.yml`, whose
paths name both sides), and the faults that need a router and nodes
together have one that starts on either side's paths, which comes with
them before step 8 marks. A commit whose paths started fewer of these has
not passed them: before a day starts, they are all run on the commits
being gated, by a dispatch, which takes every job. It goes on after the
gate, and a difference found in production is a case in it before the day
restarts.

Each case's answer from Python's real handler is checked in beside the corpus
(`tests/terminal_corpus/async_v1_answers.jsonl`) and replayed in CI. What that
guarantees is that any change (in source, `Settings`, validators, libraries or
fixtures) that alters a recorded field for any emitted case, replayed state
scenario or deferred storage fault fails the test, and the checked-in record
changes only with a reviewed `--write`. What it does not guarantee is behaviour
on requests no case sends, which is covered by adding cases and in production
by the shape-signature gap check above.

#### The calendar

What only time turns is run with the clock in hand, and there are three
clocks. The application's is injected: the owner takes an offset today, and
the auditor, the edge and Python's handlers take one the same way. The
database's is not: Spanner stamps a commit itself, so a case's rows are
seeded with the times it needs. The infrastructure's (a topic's retention,
a table's deletion policy, a page's window) runs in no test, so its
deployed values are read and held to the plan's numbers. The cases:

- a daily, a weekly and a monthly window turning under open holds, and
  under a budget alert (§4.5);
- Python keeping a retired ticket key 55 hours, and the edge keeping one
  five minutes past its policy's cache and the clock skew (§5.1);
- a lease that cannot retire while an open row names it, and can once that
  row is settled (§4.1);
- a settled row past its 30 days: the test deletes it, as Spanner does in
  the background some days later, and a zero reap's mark goes with it
  (§4.4);
- a stream at the reservation's longest life (step 12);
- the record topic's 31 days and its two pages (§4.3), by their deployed
  values.

#### Load

What a busy hour can break is of two kinds, and neither needs a customer's
busy hour to show it.

- **Wrong under contention:** a transaction aborted and retried, a deadline
  passed, a pack redelivered, two workers on one pack. A busy hour makes
  these by chance; the faults below make each on purpose, at every place
  it can happen.
- **Too slow:** a backlog at the auditor or the stager, a database near its
  CPU alarm. That is capacity, not a difference between two sides, and the
  sizes are for it: a tenth (or a quarter where it gets next to none), a half where the
  tenth has too few, and all, each under §4.6's pages
  and the 5xx gate, each with its way back. The generator that exists
  (`fastpath/cmd/loadgen`) still loads the front doors, the owner and the
  auditor under the watch (`docs/runbooks/fastpath-watch.md`). It brings
  its own charge and reaches neither Python's record, a ticket nor the
  edge's pricing (`docs/runbooks/fastpath-edge-decide.md`), so it shows
  capacity there and no match.

Requests sent through the public API from workspaces of ours would load
all of it. They would also spend money and the providers' quota customers
share, and no watch that exists holds several workspaces to one budget
before the money is spent. So such a run is the operator's to start, as a
chaos drill is, and no gate waits on one.

#### Faults, off production

The real node code runs several to a test today, with an auditor, over the
emulator and the test settle log (`fastpath/internal/service/service_test.go`),
and a generator already drives it (`streams_test.go`). The suite adds a
gateway's side, with Python's handlers behind it, and makes each fault once
with streams open, then takes it away and requires the books to close
within two minutes, with the holds' lives and the reap's floor shortened
as the tests there shorten them (`service_test.go`, `streams_test.go`;
production's reap waits two hours). Each fault names what
it should do. A page is checked
by the number it reads, held past its threshold for its window, since no
alerting runs in a test; the deployed policy is read as the calendar's
third clock is.

| Fault | Expected |
|---|---|
| a node told to stop, its hand-off done within its allowance | its holds listed for the auditor; no terminal lost; no page |
| a node killed, or its hand-off not done in time | a crashed owner's: its lease expires within 30 seconds and the auditor drains it (`docs/runbooks/fastpath-deploy.md`). Both ends are made: a stream whose gateway settles it through another front door ends by that terminal, which the auditor applies from the drain log before it reaps, and one whose gateway is gone too is charged its last snapshot |
| the settle log held past the publish deadline | the hedge or a refusal the gateway retries; nothing charged twice |
| the auditor stopped four minutes, then started | its lag passes two minutes for a minute, which is the auditor-lag page (`docs/runbooks/fastpath-alerts.md`), and is back under it within two minutes of the start; every record written once |
| a front door out of reach | the gateway's copy holds the settle (§4.2); the lease's books have every charge |
| one aborted transaction at each commit site | the retry commits; nothing written twice |
| a terminal sent twice, late, and after a reap | the stored winner answers; a snapshot's charge and a zero reap each as §4.4 has them |
| a gateway that stops before its settle is delivered or copied | that terminal is lost, as §9 says: a stream is billed at its last heartbeat, another request not at all |
| a policy refresh that changes the authority epoch or the journal region, one node keeping the old policy for its minute, with tickets signed before and after sent to both | each answer is one §4.2's table allows: a node still on the old policy may accept an old ticket that Python now refuses, 401, and the gateway's `sync`, which checks neither, then asks the lease; whichever came first, the lease stores one winner, every later final answer is that winner's, and one charge is booked |
| daily bursts on shared hot keys, repeated over several turned days, with a pack redelivered late and two pack workers at once | after each burst, every key's usage in the window it was booked in (a day, its week, its month) equals the sum of the charges booked in that window, and no follow-up is left pending |

Making these on production's nodes is a chaos drill, which the operator
starts. Its script and runbook are kept ready, and no gate waits on it.

#### The reference after a cut-over

A comparison needs two sides, and a cut-over takes one away. So no cut-over
takes all of it. Of the authorizations a step would change, one in a
hundred is left as it was before that step, and the comparison the step's
gate read goes on for it:

| Step | Its hundredth, of | is | Compared as |
|---|---|---|---|
| 8 | the leased rows it would mark | not marked at admission: Python writes its rows, and the auditor compares its record with them and writes none | step 7 |
| 11 | the marked settles the edge would answer | passed through by the edge, which prices it beside Python | step 10 |
| 12 | the marked rows it would give the second mark | not given it: Python writes its heartbeats to the row before it asks the owner | step 12's gate |
| 14 | the second-marked heartbeats the edge would answer | passed through by the edge, which checks and prices it beside Python | step 13 |
| 17 | the leased requests that do not stream which it would mark | their prices frozen and not marked: Python writes their rows, and the auditor compares | step 7 |
| 15 | the leased `/v1/messages` requests, streams or not, which it would mark | as step 17's | step 7 |

Each step's hundredth is its own: a hash of the row's authorization id
(not the lease's own, §3) with the step's number, which Python, the edge
and the auditor compute alike, taken of what the step could change before
the lease is asked anything.
One hash for all of them would pick the same authorizations each time, and
those, unmarked since step 8, are none of what the later steps change: the
later comparisons would run on nothing and find nothing. Every other step
treats an authorization in one step's hundredth as any other.

The reference is independent because it is not new: it is the path that
was right before the step, running as it ran, at a hundredth of the load
the step took away. Nothing is built for it but the hash. A difference in
it pages, blocks the next size and restarts the hold, and every step's way
back is as it was. It stays until Stage C's design (step 16) says what
takes its place.

It does not see a fault only in the new path's answering or writing, which
a shadow does not do, and step 8's keeps what an unmarked `async-v1`
settle risks today: the memory handoff's 202, which a crash can lose
(§4.2). Four things hold the first: the corpus, which runs the new
path answering and writing; the first size, at which such a fault
reaches a tenth (or a quarter, where a tenth got next to none), with the
way back a switch; the daily
check of the lease's books against the rows (§9), for every settle that
reached the lease; and §4.6's pages.

#### The standing comparison

A comparison on a route that carries everything runs for as long as the route
does, so since 2026-12-24 it is watched all the time, by two alerts
(`infra/fastpath_alerts.tf`): one for each difference, and one for about twelve hours
without a point that says one was compared. For a second region a third was added:
one that answered many in twelve hours and compared none. From step 11 on, a gate or a size is read over a
window that ends at least ten minutes before it is read, in place of a day of
its own:

- **It begins** at the last of these: every node and router that can serve has
  the code that is compared, as the gate names it; for a comparison at the edge,
  the route's weight is 100; the marks that the gate needs are on, which for
  step 13's comparison at the edge is step 12 marking every workspace that it
  can, however busy a tenth or a half is (step 12's own gate is read before its first
  mark); the cause of the last difference is mended there; and, for a size, the
  size began.
- **It is long enough** once it has four hours in a row and the numbers that a
  day needs: a thousand compared at a gate; at a size, a thousand served by the
  new path and ten of its hundredth compared. A gate needs no share of an
  earlier day's number.
- **A tenth may never have those numbers.** It is a tenth of the workspaces, of
  which a dozen or so run on leases, so it can be one of them. It counts all the
  same once it has had a whole day, with a hundred served by the new path, and by
  the rest of the rules. The size after it is then a half and not all, and the
  half needs the numbers of a size.
- **A tenth may get next to none.** One whose step's own settles come to fewer than
  fifty a day over twelve hours or more, and to fewer than a hundred in all, is far from
  its hundred and shows nothing meanwhile. The owner may then put a quarter in its place,
  for a step whose settles the edge only compares; a tenth that has more keeps its place
  and goes on to its hundred. The quiet tenth's window is closed off without its numbers,
  and only if no settle in it ended in any way but the usual few. The quarter is then the
  first size, and begins as any first size does, with nothing shown of the step yet: it
  needs the numbers of a size, not a tenth's, and all comes after it.
- **That quarter may have few tickets.** The edge compares a marked settle only when it
  comes with a ticket, and a request with an image gets none until images are on, which
  is after every workspace is marked (`fast-admission-not-streaming.md`, section 5). A
  quarter that has mostly such requests shows its marks, by its records and by its
  hundredth, which count them with a ticket or without, and hardly any of the edge's
  comparison, however long it runs. The owner may then let all follow it, for a step
  whose settles the edge only compares. The quarter is closed off as a size is, with its
  hundredth's ten and its records, but for its thousand. Few compared is also what a
  broken comparison looks like, so it counts only if the edge compared some of all
  settles in it, streams too, no settle ended in any way but the usual few, and no
  process was ended by force, not even one whose end the platform's log explains. All is
  then the first size to show the step's comparison, and nothing follows it, neither
  images nor the answers, before it has the numbers of a size.
- **It counts** by the rest of the rules of a day below: every process's totals,
  an end for each request that arrived, no difference, nothing paged. A
  difference written within the ten minutes after its end is one of its own.

A release that changes nothing on the path compared, or a node replaced, starts
nothing again. What a window gives up is the hours of the day that are not in
it: a fault that only those show is not seen before the step.
`scripts/fastpath/comparison_day.py` reads a gate, and a size of step 11, 12, 14, 15 or 17, over
four hours or more, and refuses a shorter one. A size of step 12 is a day at
most, since a process says its hundredth for the last 28 hours of admission
alone.

#### A day that counts

Before the day starts, the corpus, the calendar and the faults have passed
on the releases being gated: the fast path's, the gateway's, and the
router's code on the path compared, which is the list of paths that starts
the corpus's job. Step 7's day alone needs only the corpus: the comparer
answers nothing and writes no row, so what the calendar or a fault would find in
it reaches no customer, and its day is begun again if one finds anything on the
path compared. The calendar, the faults and the models' guards have all
passed before step 8 marks its first request. A release that changes any of
those starts the match and the day again. One that changes none does not, and a
node replaced within the day reports for the time it served. So the release that
brings the comparison of step 10 is on every node before the last day of step 8
starts, or that gate takes a day of its own, and step 13's before all are marked
at step 12, or that gate takes a window of its own. The
day is twenty-four hours in a row, and it counts when:

- every count the gate reads was reported for every ten minutes of it, by
  every node and service serving then;
- what had to be compared was, one by one, by a count the comparer does
  not keep. At a gate that is everything the gate's comparison covers
  (§8, above); at a size it is the step's hundredth. Records (step 7,
  and step 8's hundredth) are taken from the lease's books: every settle
  the lease says won, by its id. Which of them are step 8's hundredth the
  routers count as they write them, under the hour in which each one's
  request was admitted (`step=8 admitted=<hour>` in the totals of
  `metric=settle_held_back`, `services/leased_wire.py`; step 17's as `step=17` and step 15's as `step=15`), and not one whose
  answer was the authorization's disposition and no win of its own
  (`settle_already_decided`), so the count is of no more than were written
  and can be of fewer: the comparer keeps
  no count of whose a settle was, and its shares are of every settle on a
  lease. A size counts the hours that began after it did, since a settle
  admitted then is in one of its windows, whenever its row was written, and
  was compared there unless its record came short. So a size's
  thousand is read from the marked rows themselves, and the late settles
  of its windows are held to a hundredth of it
  (`docs/runbooks/fastpath-deploy.md`, "Marking settles"). Answers
  compared as they are given
  (steps 10 and 13, step 12's gate, and the hundredths of 11, 12 and 14)
  have no such list: an accepted replay writes no owner record, a check
  writes none, and a heartbeat Python refuses is never sent on. So the
  edge or Python's route, whichever compares, counts each request in the
  comparison's scope as it arrives, before anything is decided, and once
  more, by one word, as it ends: as compared (the same, or not), as counted
  apart by a reason the gate names, or as failed. It has the first before
  anything can pass it by, and what is out of the comparison's scope is a
  reason like any other. A replay is a request of its own. Each process
  writes its totals since it started, whole, every minute, and a last time
  once its last request has ended, so that a line that is lost costs
  nothing; one that nothing reached writes them all the same. A line's time
  and its totals are taken together, with no count between the two. What
  arrived and has no end is a comparison missing, which is a
  difference. The day's two ends fall between lines: what ended between the
  lines on either side of one counts against the day if it differs or failed
  (but not a settle that found the edge between two routing snapshots, which
  passes through by §5.1: one within a minute of the end that its own node told
  of), and not towards its thousand; and a difference within ten minutes of
  either end counts against the day, whether its own line or only the totals
  tell of it. A process that started within the day is counted from nothing,
  whatever its first line has. One of the edge's writes what it passed as well,
  from its start on, so that one without totals is seen. Of a process whose totals
  stop without that last line, or that has none, it is not known how it ended
  (by force, or with its last line lost, or its writer never started), nor
  what reached it after its last: the logs of requests keep only a sample. The
  day counts with such a process only if the platform's log says what became
  of it and that is nothing that a request compared did, and with no more than
  five of them.
  What differs, and in steps 9 and 10 what is counted apart, has a line of
  its own besides, with the row's authorization id and the sequence of a
  heartbeat; one counted apart gives its number among its process's of that
  word too, so that one lost is seen. Step 13 writes a line of its own for
  differences alone (`fastpath.heartbeat_differs`) and counts owner refusals,
  retries, reconciled row races, and unanswered calls on its totals line
  without per-heartbeat apart lines. Steps 9, 10 and 13 each add their totals
  with their comparison; step 1's counts are of kinds, and each is written
  once.
  The last ten minutes' are in before the day is called. The lease's books
  stay the check of what was recorded (§9);
- there was traffic of the right kind. At a gate, the comparison compared
  at least a thousand requests, and, once it has run a day, at least half
  what it did on the mean day of those it has run, up to seven. At a
  size, the new path itself (the auditor's writes, the edge's answers,
  the owner's second-marked heartbeats) served at least a thousand
  requests across the size's workspaces together, and its hundredth
  compared at least ten. No workspace has to by itself, most of
  them being quiet (`scripts/deploy/fastpath_enabler_job.sh`);
- nothing in §4.6 that pages did, and no latency it bounds was passed.

What a day then adds is what nothing above has: the customers' own mix and
timing over a daily cycle. What is given up is whatever only many days of
real traffic would show and neither the corpus, the clock, the faults, the
hundredth nor one day does, a weekday's own peak among them. Against that,
a step still has a tenth before all, under the pages;
the hundredth runs for as long as the step is on; and the corpus grows by
every difference production finds.

## 9. What could go wrong

- **Step 8 is the riskiest.** A settle recorded twice counts twice against a
  customer's key limit; one never recorded was charged with no record. §4.4
  and the spec are for that, and a daily check compares the lease's books with
  the rows.
- **A backlog at the auditor** delays records and lets a limited key overspend
  by the delay. §4.6 pages on it.
- **An owner out of reach for long** keeps the gateway retrying a marked
  settle (§4.2) until the owner answers, the winner's record is written or the
  lease closes. The gateway's copy holds it, and the lease's books still have
  every charge. Its load on the database is the front door's drain-log row, one
  per body, since a retry of the same body finds its row, and a few reads by
  key for each retry.
- **A gateway that crashes before its settle is delivered or copied** loses
  it. A stream is then billed at its last heartbeat, and any other request is
  not billed. That is today's exposure, which step 5 narrows.

## 10. Not in this plan

AWS and Azure, new accounts, strictly capped keys, several billing regions for
one customer, our own monitoring traffic (§2), ClickHouse records, and any
change to what a customer is charged.
