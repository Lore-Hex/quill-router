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

This is the usual path. When a lease's owner is out of reach, a terminal is
one more write, to the drain log, at every stage. A refund keeps today's
commits until stage C.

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
  (`services/async_settle_handler.py`). A ticket lasts at most five minutes
  and some leased requests get none, so one request can use either wire, or
  both on a retry.
- **An `async-v1` settle is accepted in memory** in production: the 202 comes
  before anything is durable. Decision 2 is stricter.
- **The lease and the row use different authorization ids,** and the gateway
  never sees the lease's envelope. Only the row's payload links them.
- **The auditor writes credit balances and its own records.** Python writes
  the authorization, generation, activity, benchmark and key-usage rows.
- **A leased settle asks for no auto-refill,** on either wire: production runs
  the `combined` surface, which attaches none to the intent, and the leased
  path returns before the direct call.
- **The reaper refunds a leased row that has no heartbeat** when it expires,
  without asking the lease (`storage_gcp_authorize.py`).
- **The frozen-price evaluator in Go is the gateway's,** not `fastpath/`'s.

## 4. Stage A: Python answers and stops writing

### 4.1 The mark

At admission a leased row is **marked**: its settle's records are the
auditor's to write. The edge and Python's own lease admission mark by the same
workspace list. A mark never changes, and a row without one is Python's, so
moving the list affects new requests only. A retried authorize finds the row
and its mark.

### 4.2 A marked settle

On either wire Python reads the row, checks and prices as today. Then, instead
of an intent or the memory handoff, it sends the front door the settle with
its full record (§4.3), and answers:

| The front door says | Python answers |
|---|---|
| the settle won, now or before | today's answer for a finished settle |
| the lease decided otherwise (refunded, released, reaped) | as today, writing those records as today |
| recorded: durable in the drain log, the order not yet decided | today's answer for a durable settle not yet finished |
| anything else | 503 |

A 503 is safe because the gateway keeps its copy and retries; §7 makes that
true for every settle before stage A starts. A retry is answered with the
lease's decision, whichever wire it uses. The gateway never hears a success
that the log does not hold.

### 4.3 The full record

Python sends the rows it would have written: the finalized authorization, the
generation, the activity event, the benchmark, and the key usage with its
shard. The auditor composes nothing, so it cannot disagree with Python.

The record has fixed, versioned fields and cannot name a table. The auditor
refuses one whose authorization, workspace or key is not the row's. The record
topic keeps 31 days instead of 7; its subscriptions cannot, and stay at 7.

### 4.4 One writer

| The lease's decision | Who writes the records |
|---|---|
| the settle won | the auditor |
| refunded, released or reaped | Python, after asking the lease, as today |

A lease decides once, so only one of them writes. As a second fence, both
write under today's guard: one transaction claims the authorization and its
reservation, each only if unsettled, and books the key usage. A redelivered
record finds its row settled and books nothing.

- A row already settled is dropped from the batch, with its key usage.
- A missing row, or one settled with another outcome, pages, and holds back
  only itself.
- The auditor marks its work done only after that transaction, so a crash
  repeats it harmlessly.

Before any row is marked, the reaper learns to ask the lease about every
marked row, as it already does for a stream with heartbeats. It pushes the
expiry out while the lease or the auditor is not finished, so such rows cannot
crowd its scan, and pages when one is overdue.

The TLA+ spec, `RecordHandover`, passes in CI before the code. It models a
settle on each wire, a refund, a reap, the reaper, the auditor with redelivery
and a crash at each step, and a list changed mid-request. Every settle that
won is recorded and counted on its key exactly once. Nothing else adds key
usage or a generation, and every request still ends with its outcome recorded.

### 4.5 What follows a settle

In that same transaction the auditor writes one **follow-up** for each key in
the batch: the workspace, the key, one of the batch's authorizations, its
model and provider. A control-plane worker drains the new table and calls
today's functions: the refill check, the budget email and the milestone. The
refill keeps its idempotency key, from the authorization named.
`AutoRefillHandoff` covers it before it ships.

The table and worker ship first, with nothing writing to them. Unmarked
requests keep what they do today.

### 4.6 What a customer can notice

A request's record and its key's usage appear when the auditor's batch
commits, not with the settle. Until then a billing lookup says pending, and a
key's spending limit does not see the request. Step 7 measures that delay.
Stage A starts only if 99% are under 30 seconds, and pages past two minutes.

## 5. Stage B: Go answers

### 5.1 Settles

The load balancer sends settles to the edge, with today's long timeout. The
edge answers a marked `async-v1` settle with a valid ticket, and passes
everything else through, unchanged: refunds, the older wire, an expired
ticket, anything it cannot decide. Passing through is always safe (§1), and Go
never answers 404 or 409 of its own, which the gateway takes as final.

It reads the row by its key and trusts what Python trusts, no more. Nothing is
added to what the gateway sends. Every check Python makes on that wire is
ported: the ticket against the row, eligibility, usage, snapshot hash, charge,
and a repeat with a different body. The gateway's evaluator is copied in, with
the golden vectors that hold it to Python's. So is the full record. Until it
answers, the edge does all this beside Python and compares.

Coverage is then whatever share of settles carry a live ticket. Step 1 counts
that, and why the rest do not, before anything is built.

### 5.2 Heartbeats

The owner already logs every heartbeat before it is answered. Three changes
make the row's copy unnecessary:

1. The log carries what the row does: every token count and the endpoint. The
   reader ships a release before the writer.
2. The owner enforces what the row's transaction does: sequence and replay,
   counts never falling, the endpoint fixed by the first heartbeat. Pricing,
   the token budget and the prompt's overrun of its estimate stay in Python's
   pure functions, then are ported with golden vectors.
3. The lease's answer about a reap carries the snapshot, and Python writes the
   reap's records from it.

A second mark, set at admission, says a stream's heartbeats live in the lease.
Python stops writing for those first. Then the edge answers, reading the row
once per stream. A stream keeps its mark to the end, so no switch moves a live
one. An owner that moves ends its streams no more often than today.

`qcp:tools/verify-stage-d-stream.py` reads heartbeats from the row on every
gateway rollout. Its workspace is never marked, and a test holds it so.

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

One release, before stage A:

- A settle that fails once goes to the gateway's bucket, not after six tries.
  So does one in flight at shutdown, and the kinds that are not queued today.
- A settle whose outcome is unknown is never followed by a refund.
- `async-v1` settles state their times. The router accepts the field first.

**`/v1/messages` (decision 9)** is a second release. The router and the edge
learn that route's streams, tickets and usage first, behind a capability the
new gateway declares, so an old gateway's streams stay on Python.

## 8. Steps

| # | Step | Where | Way back |
|---|---|---|---|
| 1 | Count leased settles by wire, and why one has no ticket | router | - |
| 2 | One winner the auditor cannot finish no longer holds up its batch | Go | the pin |
| 3 | `RecordHandover`; `AutoRefillHandoff` covers follow-ups | proofs | - |
| 4 | The follow-up table and worker; the reaper asks the lease | router | revert |
| 5 | The gateway's first release (§7) | gateway | roll back |
| 6 | Python sends the full record; the topic keeps 31 days | router | a setting |
| 7 | The auditor compares that record with Python's rows, writing none | Go | a flag |
| | **Gate: match** | | |
| 8 | **Stage A:** mark one workspace, then 10%, then all | router, Go | unmark |
| 9 | Heartbeats in full on the log; the owner enforces them | Go | a flag |
| 10 | Settles reach the edge, which prices beside Python | infra, Go | the route |
| | **Gate: match** | | |
| 11 | **Stage B:** Go answers settles, one workspace, then 10%, then all | Go | a list |
| 12 | Python stops writing heartbeats, then Go answers them, the same way | router, Go | unmark |
| 13 | `/v1/messages` (§7) | all | the capability |
| 14 | Stage C's design | - | - |

Steps 1 to 5 can be built at once. Each size in steps 8, 11 and 12 holds for a
week.

**Match** means seven days in a row with no unexplained difference:

- The requests compared are every settle the lease's own books say won, not
  the ones both sides happen to have. One missing after ten minutes is a
  difference.
- Step 7 compares every field, the charge and each key's usage. Step 10
  compares the answer, the charge and the full record.
- A difference with a harmless cause is listed by name before the week starts.
  Any other restarts it.

## 9. What could go wrong

- **Step 8 is the riskiest.** A settle recorded twice counts twice against a
  customer's key limit; one never recorded was charged with no record. §4.4
  and the spec are for that, and a daily check compares the lease's books with
  the rows.
- **A backlog at the auditor** delays records and lets a limited key overspend
  by the delay. §4.6 pages on it.
- **A gateway that crashes before its first settle attempt fails** loses that
  copy. A stream is then billed at its last heartbeat, and any other request
  is not billed. That is today's exposure.

## 10. Not in this plan

AWS and Azure, new accounts, strictly capped keys, several billing regions for
one customer, our own monitoring traffic (§2), ClickHouse records, and any
change to what a customer is charged.
