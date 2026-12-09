# Terminals and records off the request path

Status: **plan, not built.** The operator made the decisions in §2 on
2026-12-09. This is stage E4 of
[`fast-admission-enclave-direct.md`](fast-admission-enclave-direct.md), with
E3's heartbeats, cut into pull requests. It wins where they differ.

Code was read at quill-router `f4277c597` and quill-cloud-proxy `9e19ab91`
(prefixed `qcp:`).

## 1. What this buys

A leased request is admitted without touching its customer's balance row. It
still costs Spanner, per request:

| Step | Today | Stage A | Stage B | Stage C |
|---|---|---|---|---|
| Authorize | one insert commit | same | same | none, unless the client sent a retry key |
| Stream heartbeat | one read-write transaction each | same | none | none |
| Settle | an intent commit and a records commit, with reads | reads | reads | none |
| Records and key usage | in the settle's commit | in the auditor's batches | same | same |

This is the usual path. When the lease cannot confirm a settle, it costs what
it costs today, at every stage. Refunds and reaps always do, until stage C.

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
   after the new way has run beside today's and matched it.
3. **Records:** Spanner in batches now, ClickHouse later.
4. **Heartbeats:** no database write; Go keeps track.
5. **Client retry keys:** keep one database write, for those requests only.
6. **AWS and Azure:** stay on Python until Google is finished.
7. **Brand-new accounts:** stay on Python.
8. **Strictly capped keys:** stay on Python.
9. **`/v1/messages` streams:** the gateway gains heartbeats for them, so they
   can join.
10. **Regions:** one billing region per customer.
11. **Proof before scaling up:** real growth. A load test only before a
    customer who would triple our traffic.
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
  refill to its intent for the control plane's refill drain. A change of its
  own fixes this before step 8: the refill queue checks each such settle once
  its charge is booked, never after one that ended uncharged, against a
  balance that counts what open leases hold as unspent. On `async-v1` a settle
  still sends no budget email and records no milestone, a defect to fix on its
  own.
- **The reaper refunds a leased row that has no heartbeat** when it expires,
  without asking the lease (`storage_gcp_authorize.py`).
- **A terminal the lease had already ended otherwise is left undecided**
  (`services/fastpath_settle.py`): on an open lease, any terminal after
  another kind won; on a closed one, a refund after a settle or after the
  auditor's zero reap of a hold no heartbeat reached. A closed lease's settle
  after a refund or a release, and its refund after a release, are decided.
  A release has no intent to record it, so a late terminal after one dies on
  an open lease and its rows stay open.
- **The `async-v1` frozen-price evaluator in Go is the gateway's.**
  `fastpath/` has only the routing snapshot's estimate, for admission.

## 4. Stage A: Python answers and stops writing

### 4.1 The mark

At admission a leased row is **marked**: its settle's records are the
auditor's to write. The edge and Python's own lease admission mark by the same
workspace list. A mark never changes, and a row without one is Python's, so
moving the list affects new requests only. A retried authorize finds the row
and its mark. Video jobs are never marked: their reads and their 409 read the
row's settle at once. Beside the mark the row keeps an open copy of it,
cleared in the transaction that settles the row, with a null-filtered index,
so open marked rows can be counted by a seek. The mark's value names every
mark the row has, so step 12's second mark (§5.2) needs no schema change. Step
6 adds both columns and the index, run by hand before the change merges, since
a change under `scripts/deploy/` starts a rollout, which migrates, and waited
to be ready.

Every reader of the mark is live before the first one is set, the settle
drain's service included: it deploys after the others and copies only the
settings listed for it, so each setting it needs joins that list. It refuses
an empty copy today, so a setting that may be empty, such as a workspace
list, is named there as one that may.

To roll back past a reader, unmark first, then wait until no marked row is
open (the index above) and no follow-up row (§4.5) is pending, claimed or
waiting to retry; today's drains cannot read either. An open marked row is
one whose records nobody has written: one in flight, one whose winner the
auditor has not reached, or one held in §4.4's table, whose open copy only
the transaction that finally settles it clears. Both are counted, not timed.
The auditor's packs are not: unmarked leases add one every second, so that
count never reaches zero.

### 4.2 A marked settle

On either wire, and in `sync` mode, Python reads the row, checks and prices as
today. Then it asks the lease, with the full record (§4.3):

| The front door says | Python |
|---|---|
| this settle won, now or before | answers that it is finished, and writes nothing |
| the lease decided otherwise (refunded, released, reaped, or a closed lease's zero reap) | writes those records and says so |
| anything else: recorded, failed, a closed lease with no outcome yet, no answer | writes today's intent and answers as today |

So a bad minute is today's path, not an error. The drain asks the lease again
for that intent, with the same full record, and follows the same table: when
the settle won it only marks the intent done. In `sync` mode, which keeps no
intent, the last line is today's 503, and the gateway retries.

A marked settle never uses the memory handoff, and has the older wire's time
limit, since it now waits for the lease: the route's outer limit grows to it,
and the handler keeps its 2 s limits for a settle that is not marked. The
`async-v1` checks that protect the intent table (its health, a workspace's
pending total, the regions that may write it, the ticket's `async_eligible`)
apply only where an intent is written.

Python asks the lease only for a settle it would accept fresh today. On
`async-v1` outside `sync` mode that means after the switch that turns the wire
off, the ticket's expiry, and the pilot's workspaces. A live ticket with the
wrong authority epoch or journal region is refused, 401, as today. A ticket
that passes only the lookup checks gets today's answer from the row, an
existing intent, or the lease's read-only disposition, never a settle at the
lease, so turning the wire off, revoking tickets or removing a workspace still
refuses new settles.

For a settle that passes those, Python reads the intent table, then asks the
lease, on every wire and mode. With no intent, or one with the same body, it
asks with the full record, so an intent the drain marked done because the
settle won, whose records the auditor has not committed yet, is answered
finished from the lease's answer, never with the `done_row_unreadable` 503 of
`sync` mode. With an intent whose body differs it asks only for the lease's
read-only disposition: a decided lease is answered with its decision, and
otherwise the retry gets today's 409, so a different body never wins at the
lease over an accepted intent. An expired ticket outside `sync` mode stays on
the lookup path above: pending, or `sync_required`, until the winner or the
row is written, and the gateway then uses `sync` mode, which asks the lease.

Once the lease has decided, a retry is answered with its decision, whichever
wire it uses, and even if its body differs. `async-v1` says 409 to that today;
the gateway takes both as final.

### 4.3 The full record

Python sends the rows it would have written: the finalized authorization, the
generation, the activity event, the benchmark and the key usage. It reads no
setting for them that today's settle does not, and the record says nothing
about follow-ups (§4.5), so a setting changed between retries cannot change
its bytes. The auditor composes nothing, so it cannot disagree with Python
about what happened. It picks only the key's usage shard.

The same settle always makes the same bytes, with its times from the row and
the settle, never the clock. Only retention times are the writer's commit,
stamped outside the bytes, as Python stamps them at commit today. A retry then
adds no second row to the drain log, which would hold more of the customer's
balance. A retry on the other wire is a different body and may make different
bytes, so the drain log raises a lease's allocation only by what the
authorization's earlier rows have not (step 6, Go first).

The record has fixed, versioned fields and cannot name a table. Where a settle
came from (the route and its wire, or the drain) is not in it: it travels as
an attribute of the record's message, outside the bytes. The staged record
keeps every origin it was seen with, merged and never overwritten, and the
auditor copies them onto the authorization's row in the transaction that
writes it, before the staged record is dropped. So the same settle's bytes are
the same from every path, and every winning settle keeps where it came from,
whether or not it reached the drain log. The auditor opens the envelope on the
row, with the front door's current and accepted envelope keys, which step 8
gives it. A record whose lease, authorization, workspace or key is not that
row's, whose charge is not the winner's, or that cannot be read, is never
written: it moves to §4.4's table and pages, and does not hold up its batch.
So does a winner whose record is not staged ten minutes after its pack, so one
lost record cannot hold up the pack. The record topic and its subscriptions
keep 31 days instead of 7.

### 4.4 One writer

| The lease's decision | Who writes the records |
|---|---|
| the settle won | the auditor |
| refunded, released or reaped | Python, after asking the lease |

A lease decides once, so only one of them writes. As a second fence, both
write under today's guard: one transaction claims the authorization and its
reservation, each only if unsettled, and books the key usage. A redelivered
record finds its row settled and books nothing.

The auditor runs Python's statements, not new ones: they keep heartbeat fields
already on the row, book a deleted or resharded key as today, and take the
window at commit. Whoever writes also starts both rows' retention, unless an
intent of theirs is unfinished; that intent's completion then does, as today.
Today's leased finalize starts it only through an intent's done mark, so a
writer with none, the auditor or the reaper, starts it in its own
transaction (step 4 for the reaper).

- A row already settled is dropped from the batch, with its key usage, and is
  not an error: each row's count is checked apart.
- A missing row, or one settled with another outcome or another cost, pages.
  It moves, with its record, to a table of its own in the transaction that
  finishes its batch, so neither blocks the other nor expires with the lease.
- The auditor marks its work done only after that transaction, so a crash
  repeats it harmlessly.
- A batch fits Spanner's mutation limit with every winner's tables and the
  follow-up rows, and takes workspace and key rows in one order, so the
  auditor's two workers do not deadlock.

Before any row is marked, the reaper learns to ask the lease about every
leased row, as it already does for a stream with heartbeats, and to record
what the lease decided. It pushes the expiry out while the lease or the
auditor is not finished, so such rows cannot crowd its scan, and pages when
one is overdue. A marked row whose lease says the settle won is the auditor's:
the reaper pushes its expiry, and never logs it as settled without an intent.

The TLA+ spec, `RecordHandover`, passes in CI before the code. It models
retries, refunds, reaps, the drain, the reaper, and the auditor with
redelivery, and a crash at each step. Every charge the lease made, for a
settle or a reap, is recorded and counted on its key exactly once (or never,
as today, on a key since deleted); a refund or a release is neither; and every
request ends with its outcome recorded.

### 4.5 What follows a settle

A marked settle that won leaves no intent, so the refill request cannot ride
one, and a settle that fell back to today's intent (§4.2's last line) has
none attached on most surfaces. A row per settle would also bring back a
commit per request and swamp today's refill drain, which claims and resolves
one row at a time. So the follow-ups are per workspace:

- In the transaction that writes a batch's records, the auditor upserts one
  follow-up row per workspace for the marked settles that transaction moved
  from open to settled, so a redelivered record adds nothing and neither does
  a fallback intent's row. It reads no setting. Every such row asks for a
  refill check and a milestone, names the keys whose usage the batch booked,
  for their budget checks, and carries the latest settle's model and
  provider, which the milestone logs.
- An upsert adds to a pending row: it unions the keys, keeps the earliest due
  time and the latest model and provider, and bumps the row's generation.
- The control plane's follow-up drain claims a row, reads the current
  settings and decides: the refill check under a key of the row's own
  (today's in-flight check stops a second charge while one is pending), each
  named key's budget check, and the milestone. It reads a balance with every
  settled charge booked. It finishes the row only if its generation has not
  moved; one that moved while claimed goes back to pending, due at once, so a
  batch that lands during a check is checked again. It never runs after a
  refund or a reap, which write no such row.

Python makes no refill check, sends no budget email and records no milestone
of its own for a marked settle: the follow-up drain does all three, after the
records are booked, as today's settle does them after its own booking. A
budget email then follows the records, a moment later than today, and a
settle Go answers later drops none of them. Step 8 marks nothing until the
follow-up drain does all three, and its tests cover both wires, a fallback
intent, both orders of the auditor's batch and the drain's done mark, and a
single request that crosses a budget threshold, whose records commit after
its answer, with no request after it.

### 4.6 What a customer can notice

A request's record and its key's usage appear when the auditor's batch
commits, not with the settle. Until then a billing lookup says pending,
`/v1/generation` says not found, as it does for `async-v1` today, and a key's
spending limit does not see the request. The other reads of a key's usage or
of activity lag the same way: `/v1/key`, `/v1/keys`, the authorized apps,
`/v1/activity` and its charts, and MCP's generation lookup.

`/v1/settlements` reads an `async-v1` intent today, and still does. While a
marked authorization's row is open, it also asks the lease, read-only: a
settle the lease says won is finished, with the lease's cost and its times
from the row and the record. So an answer that said finished never goes back
to pending, and a cost is never null. For a marked request with no intent that
is its only source; one the lease has not decided stays not found, as today. A
refund's status keeps today's answers. The gateway's recovery read
(`/internal/gateway/authorizations/{id}/disposition`) asks the lease the same
way, so it answers finished, not `intent_durable`, for a settle that won.

Step 7 measures how soon a record is ready to write, and step 8's first
workspace how soon it is written. Neither goes on unless 99% are under 30
seconds. Past two minutes pages.

## 5. Stage B: Go answers

### 5.1 Settles

The load balancer sends both settle paths to the edge with a route timeout of
their own, as authorize has, set from the router's settle deadline rather than
Cloud Run's. Their split is between today's `control_terminal_c1` and the
edge, never the multi-region backend authorize falls back to, since only some
regions accept `async-v1`, and the deploy watchdog learns to read a split
route. A stopping node finishes what it has in flight within that timeout, so
the unit's stop timeout, the balancer's draining and the server's own
`Stopping` grow past the hand-off, that timeout and its own drain. A failing
process skips the hand-off, so its failure exit stays past `Stopping` and its
drain, and under the startup test's cap. Running nodes ignore a changed
startup script, so step 10 replaces them under new names. The edge answers a
marked `async-v1` settle that has a live ticket and that the lease says won.
It passes everything else through, unchanged: refunds, the older wire, an
expired ticket, a lease that cannot confirm, anything it cannot decide.
Passing through is always safe (§1). Go never answers an error of its own, and
never writes the drain log: that is Python's, so one settle is never there
twice. So the edge settles through an owner-only call: it publishes the full
record and asks the owner, and an owner it cannot reach, or a past cutoff,
passes through. Today's `FrontDoor.Settle` appends to the drain log then, so
it is not the edge's call. An `async-v1` settle carries no boot header, so the
edge reads a settle's body without one.

It reads the row by its key and trusts what Python trusts, no more. Nothing is
added to what the gateway sends. Every check Python makes on that wire is
ported: the ticket against the row, eligibility (the billing exclusions and
the route's decision; the ticket's `async_eligible` guards only the intent
table, §4.2), usage, snapshot hash and charge. The gateway's evaluator is
copied in, with the golden vectors that hold it to Python's. So is the full
record, with the provider's name from the routing snapshot. Two things the
edge does not have today come first: the keys that verify tickets, current and
next so a rotation outlasts the policy's cache (Python learns a set too), with
the epoch, issuer and audience Python checks, the switches that turn
`async-v1` off, and the workspaces it answers for. All are in the edge policy
the router signs. Its parser refuses a field it does not know, so every node
reads the new fields before the router publishes them. Until it answers, the
edge does all this beside Python, and compares it with the record Python
published.

Coverage is then whatever share of settles carry a live ticket. Step 1 counts
that, and why the rest do not, before anything is built.

### 5.2 Heartbeats

The owner already logs every heartbeat before it is answered. Three changes
make the row's copy unnecessary:

1. The log carries what the row does: every token count and the endpoint, on
   every heartbeat. Go reads the new fields in one release and logs them in
   the next; then the router sends them, still writing the row. None is rolled
   back past the one after it.
2. The owner enforces what the row's transaction does: sequence and replay,
   counts never falling, the endpoint fixed by the first heartbeat, and the
   first heartbeat's own rules. Pricing, the token budget and the prompt's
   overrun of its estimate stay in Python's pure functions, then are ported
   with golden vectors and the catalog's provider and model they read.
3. The owner, the auditor, the stored winner and the lease's record keep the
   last snapshot through a reap, so the lease's answer carries it, after the
   lease is retired too, and Python writes the reap's records from it. Whether
   a reap has a snapshot is then read from the answer, not the row. The
   auditor's zero reap of a hold no heartbeat reached has none: the reaper
   records it as a refund (step 4), a settle that arrives after it keeps its
   own generation at no cost, and a refund records a refund.

A second mark, set at admission and only beside the first, says a stream's
heartbeats live in the lease. The reaper asks the lease about a row with
either. Python stops writing for those streams first. Then the edge checks and
prices them beside Python, and once that matches, answers, reading the row
once per stream on each node that serves it. A node passes a heartbeat
through, and forgets the row, whenever the owner answers that the stream is
finished or asks it to retry. Python's answer says whether a refusal was its
own check or the owner's, in a header the gateway ignores, so the edge's
verdict can be compared with Python's own. Which workspaces the edge answers
heartbeats for is in the signed edge policy, as for settles: every node reads
the field before the router publishes it. Both heartbeat paths get a route
timeout of their own, set from Python's heartbeat deadline, as settles do
(§5.1); the edge backend's default would cut a slow one. The edge's heartbeat
path ports the boot header check, the heartbeat switch Python reads, and the
trace header Python passes on. A stream keeps its marks to the end, so no
switch moves a live one. An owner that moves ends its streams no more often
than today.

`qcp:tools/verify-stage-d-stream.py` reads heartbeats from the row on every
gateway rollout, and `synthetic/cli.py --expect-stage-d` every few minutes.
Their workspaces are never marked, and a test holds it so.

## 6. Stage C: no row

A separate design, with its own spec, reviewed before any of it is built. It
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

Nothing above needs a gateway release. Two make it better:

- **A safer copy (decision 2).** A settle that fails once goes to the
  gateway's bucket, not after six tries. So does one in flight at shutdown,
  and the kinds that are not queued today. A settle whose outcome is unknown
  is never followed by a refund. `async-v1` settles state their times, once
  the router accepts the field.
- **`/v1/messages` (decision 9).** The router and the edge learn that route's
  streams, tickets and usage first, behind a capability the new gateway
  declares, so an old gateway's streams stay on Python.

Decision 2 needs the first before any workspace is marked.

## 8. Steps

| # | Step | Where | Way back |
|---|---|---|---|
| 1 | Count leased settles by wire, and why one has no ticket | router, Go | - |
| 2 | A drain-log refund with no boot, from its record or its hold's row, no longer holds up its batch; its record keeps none | Go | the pin, once no such batch is pending |
| 3 | `RecordHandover` | proofs | - |
| 4 | The reaper asks the lease about every leased row, and a late terminal records what it decided; a writer with no intent starts both rows' retention; the router accepts times | router | revert |
| 5 | The gateway's safer copy (§7), after 4 | gateway | roll back |
| 6 | The drain log raises an authorization's allocation once; Python's route and its drain send the full record, with where it came from beside it; the topic and its subscriptions keep 31 days; the mark's columns and index, the origins column and §4.4's table | DDL, then Go, then router, infra | a setting |
| 7 | The auditor compares that record with Python's rows, writing none | Go | a flag |
| | **Gate: match** | | |
| 8 | **Stage A:** the auditor can write, with the envelope keys and the per-workspace follow-up row (§4.5), on every node; the control plane drains it, for the refill, the budget email and the milestone; settlement status falls back to the row. Then mark one workspace, then 10%, then all | DDL, then Go, then router | unmark (§4.1) |
| 9 | Heartbeats in full on the log, in two releases; the owner enforces them, and keeps a reap's snapshot | Go, then router | a flag, until 12 |
| 10 | Settles reach the edge, on replaced nodes, which prices beside Python; the billing 5xx alert and gate read the edge's answers; the per-source request ceiling is checked for room | Go on every node, then router (the policy's fields), then infra: new nodes, old ones retired by a hand apply (the automated one refuses a delete), then the route and deploy scripts | the route |
| | **Gate: match** | | |
| 11 | **Stage B:** Go answers settles, one workspace, then 10%, then all | router (the policy's workspaces) | the route |
| 12 | Both marks at admission; Python stops writing heartbeats, the same way, and says whose a refusal is | Go, then router | unmark; live streams finish |
| 13 | Heartbeats reach the edge, which checks and prices them beside Python | Go on every node (the policy's heartbeat field), then router (the field), then infra and deploy scripts | the route |
| | **Gate: match** | | |
| 14 | Go answers heartbeats, the same way | router (the policy's workspaces) | the route |
| 15 | `/v1/messages` (§7) | all | the capability |
| 16 | Stage C's design | - | - |

Steps 1 to 4 can be built at once. The rest go in order. Each size in steps 8,
11, 12 and 14 holds for a week.

**Match** means seven days in a row with no unexplained difference:

- The requests compared start from the lease's own books, not from the ones
  both sides happen to have. One missing after ten minutes is a difference.
- Step 7 compares the authorization, the reservation and the generation, read
  by key. The activity and benchmark events are gone in seconds and a key's
  usage is a running total, so golden vectors from Python's own statements
  hold those.
- Step 7 compares every settle the lease says won.
- Step 10 compares the answer, the charge and the full record for every marked
  `async-v1` settle with a live ticket. Every other settle the lease says won
  is accounted for by where it came from, kept on its authorization's row
  (§4.3), and by the edge's count of what it passed through and why.
- Step 13 compares, for each heartbeat, the edge's own verdict with Python's
  before the owner is asked: the exact status and reason of a refusal, or an
  accept with its running charge, cap and clamped running total. The owner's
  own refusals (sequence, replay, counts, endpoint, a finished stream) are
  counted apart, by the header that says whose a refusal is (step 12), since
  the edge in shadow does not ask the owner.
- A difference with a harmless cause is listed by name before the week starts.
  Any other restarts it.

## 9. What could go wrong

- **Step 8 is the riskiest.** A settle recorded twice counts twice against a
  customer's key limit; one never recorded was charged with no record. §4.4
  and the spec are for that, and a daily check compares the lease's books with
  the rows.
- **A backlog at the auditor** delays records and lets a limited key overspend
  by the delay. §4.6 pages on it.
- **A gateway that crashes before its settle is delivered or copied** loses
  it. A stream is then billed at its last heartbeat, and any other request is
  not billed. That is today's exposure, which step 5 narrows.

## 10. Not in this plan

AWS and Azure, new accounts, strictly capped keys, several billing regions for
one customer, our own monitoring traffic (§2), ClickHouse records, and any
change to what a customer is charged.
