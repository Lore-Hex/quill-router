# Terminals and records in Go

Status: **plan, not built.** The operator made the decisions in §2 on
2026-12-09. This is stage E4 of
[`fast-admission-enclave-direct.md`](fast-admission-enclave-direct.md), with
E3's heartbeats, cut into pull requests. Where it differs from the older
documents it says so, because the code has moved since they were written.

Code was read at quill-router `f4277c597` and quill-cloud-proxy `9e19ab91`
(prefixed `qcp:`).

## 1. What this buys

The Go edge admits a request under a lease without touching its customer's
balance row. The request still costs Spanner, per request:

| Step | Writer | Today | After |
|---|---|---|---|
| Authorize | Go edge | one insert commit (authorization and zero-hold reservation) | none, unless the client sent its own retry key |
| Each stream heartbeat | Python | one read-write transaction | none |
| Settle or refund | Python | an intent commit and a finalize commit, with strong reads around them | none |
| Lease money, records, key usage | Go auditor | lease money only, in batches | all of it, in batches |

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
12. **Our own monitoring traffic:** stays off Go.

Decisions 6, 7, 8, 10 and 12 keep what exists and need no code.

## 3. What the code does that the older documents do not say

- **There are two settle wires.** The older one posts measured usage and
  Python prices it. The newer, `async-v1`, posts the frozen
  `billing_snapshot` that authorize answered, a signed `settlement_ticket`
  bound to its hash, the raw usage, and the charge, which the server
  recomputes and must equal (`services/async_settle_handler.py`, `price`).
  The edge already gets tickets for requests it admits itself
  (`fastpath/internal/edge/ticket.go`).
- **`async-v1` is accepted in memory.** `TR_ASYNC_SETTLE_HANDOFF_MODE=memory`
  answers 202 before anything is durable. Decision 2 is stricter than that.
- **The lease and the row use different authorization ids.** The owner mints
  `gwa-` + lease + random (`store/ids.go`). The edge mints `gwa-` + uuid4
  (`gwauth/ids.go`) for the row, the gateway, the ticket and the generation
  id. They meet only in the row's payload.
- **The gateway never sees the envelope** the front door settles against. It
  is only in the row's payload, so without the row a terminal cannot find its
  lease.
- **The envelope holds no prices.** The older plan's "price from the
  envelope" has nothing to read. The `billing_snapshot` is what exists.
- **The auditor writes none of production's tables.** Its records are its own
  (`tr_lease_record`); Python writes the authorization, generation, activity,
  benchmark and key-usage rows.
- **Auto-refill, budget emails and milestones hang off Python's settle.** An
  `async-v1` settle already asks for no refill.
- **The gateway is further on than the plan says.** It declares heartbeats,
  marks retry keys it minted itself, and parks settles it could not deliver
  in a bucket (GCP only). It writes there only after its retries fail, so a
  crash during them loses the charge.

## 4. Design

### 4.1 Go settles `async-v1`, and nothing else

Go answers a settle only when it carries a ticket and a snapshot. It then
prices with the frozen-price evaluator that both sides already share, so
decision 1 holds by construction, and none of Python's catalog, tier, fee or
markup branches is ported. A settle on the older wire goes to Python as today.

So coverage grows by making more requests `async-v1`, which the gateway and
Python already negotiate per request, not by teaching Go to price. The first
measurement (§5, M0) is how many leased settles carry a ticket, and why the
rest do not.

Python signs each ticket today, one call per authorize. That stays until the
insert is gone, then Go signs (§5, step 12).

### 4.2 One authorization id

The edge uses the owner's id for the row, the ticket, the generation and the
answer. The owner mints it at admission, so the ticket is asked for after the
admit rather than before it; it still runs beside the insert. Everything
downstream then shares one id: the log, the drain rows, the winners, refunds,
releases and reaps, with no new log field.

Before it ships, a test lists every place that matches or bounds an
authorization id, in both repositories, and passes each the 48-character form.

### 4.3 The gateway returns the envelope

Authorize's 200 gains one opaque string, the envelope, which the owner has
already authenticated. The gateway sends it back unchanged on that
authorization's heartbeats, settle and refund, as a header,
`X-TR-Lease-Envelope`, and keeps it with a parked settle.

A header, not a body field: heartbeat and `async-v1` bodies refuse unknown
fields, a body is signed and frozen for replay, and Python ignores a header it
does not know. A gateway that sends none is answered by Python.

### 4.4 Answering a terminal

For a settle or refund with an envelope, the edge:

1. checks what Python checks first: the internal token, and a boot signature
   if one is sent, a bad one being 401 `boot_not_accepted`;
2. verifies the envelope, the ticket and the snapshot's hash, prices, and
   refuses a charge that differs, as Python does;
3. publishes the full record, then the terminal through the owner, and waits
   for both acknowledgements (§4.9 of the main design);
4. answers in Python's shape.

Rules, because the gateway drops its copy on any status below 400:

- **No success before the log confirms.** A publish that fails or times out
  is 503.
- **Never 404 or 409 for something Go does not know.** The gateway's sweeper
  takes those as final. Anything Go cannot decide goes to Python unchanged.
- **The first terminal wins,** as the owner and drain log already ensure, and
  a repeat gets the first one's answer.

### 4.5 One writer for each request's rows

Today Python's settle route, its drain and its reaper can each finalize a
row, and its `settled = false` guard lets one win. The auditor becomes a
fourth. Two rules keep it exactly once:

- **The writer is chosen at admission** and stored on the row. It is never
  read from a switch when the terminal arrives, so flipping a switch cannot
  strand or double a request in flight.
- **The auditor writes under the same guard,** in one transaction per batch:
  the rows, the key usage and the claim together. A row whose claim does not
  match is dropped from the batch, not counted.

This is a new protocol, so its TLA+ spec, `RecordHandover`, passes in CI
before the code: four writers, redelivery, a switch flipped mid-request, a
crash at each step; every settled request's rows and key usage written exactly
once, and none for one refunded.

### 4.6 Side effects

| Effect | Who does it after |
|---|---|
| Auto-refill | a durable trigger the auditor writes with the batch, once per workspace, drained by today's drain. `AutoRefillHandoff` changes first |
| Budget email, milestone | the same trigger |
| Activity, benchmark, ClickHouse | the auditor, from the full record, through today's outbox tables |
| Metadata webhooks, latency feedback | unchanged: leased settles already have none |

### 4.7 Heartbeats

The owner already has each heartbeat on the log before it is answered, and
the auditor already reaps the right money from it after an owner dies. Go
also needs the full token counts and the endpoint in the snapshot it logs,
and Python's checks: counts never fall, the endpoint is a candidate, the
charge is within the cap.

The gateway's rollout gate reads `heartbeat_seq` from Python's row
(`qcp:tools/verify-stage-d-stream.py`). Its workspace is our own monitoring,
which decision 12 keeps on Python, and a test holds it there. Otherwise every
gateway rollout would stop.

An owner that moves must never answer `unknown` to a live stream: anything
but `accepted` ends it.

### 4.8 Dropping the insert

Last, per workspace. Every reader of the two rows needs an answer without
them: settle, refund, disposition, evidence, settlement status, customer
billing lookups, replay, the reaper and the refill drain. They read the
auditor's rows, and `pending` until those are written.

Requests whose retry key is the client's keep the insert (decision 5). The
gateway marks the keys it mints; every other key counts as the client's.

## 5. Steps

Each is small, has a switch or changes nothing observable, and has a way back
that needs no deploy until step 11.

| # | Step | Where | Gate to the next |
|---|---|---|---|
| M0 | Count leased settles by wire, and why one has no ticket | router | a week of counts |
| 1 | A winner the auditor cannot finish holds up only itself, and a drain-log refund always carries its boot | Go | - |
| 2 | One authorization id (§4.2) | Go, router | every consumer passes |
| 3 | `RecordHandover`; `AutoRefillHandoff` changed | proofs | passes in CI |
| 4 | Router takes the header and timings; refill leaves the intent (§4.6) | router | - |
| 5 | One gateway release: return the envelope; park a settle at its first failure and at shutdown; send timings; `/v1/messages` heartbeats | gateway | a normal rollout |
| 6 | The full record: Python sends everything the rows need | router, Go | golden vectors match |
| 7 | The auditor composes the rows and writes none; a comparator reads both | Go | **match**, below |
| 8 | The auditor writes the rows, one workspace, then more | Go | a week at each size |
| 9 | Terminals reach the edge, which passes them all to Python and prices beside it | infra, Go | **match** |
| 10 | Go answers refunds, then settles, then heartbeats, one workspace, then more | Go | a week at each size |
| 11 | Drop the insert, one workspace, then more | Go | a full retention window after 10 |
| 12 | Go signs tickets; records to ClickHouse | Go | - |

**Match** means seven days in a row with every charge equal to the
microdollar, every key's usage equal, and every record field equal, for every
request in the cohort. A difference with a known harmless cause is listed by
name in the comparator before the week starts, never waived after. One
unexplained difference restarts the week.

Steps 1 to 3 and M0 need nothing from each other and start together.

## 6. What could go wrong

- **Step 8 is the riskiest.** Four writers can finalize one request, and key
  usage added twice is a customer billed against a limit they did not reach.
  §4.5 and the spec are for that.
- **Step 11 cannot be undone** for a request already in flight. Its switch
  stops new requests only, and drains the rest.
- **A gateway that crashes before its first settle attempt fails** still loses
  that copy. Step 5 narrows the window; closing it needs a copy written before
  each settle. A stream is then billed at its last heartbeat, and any other
  request is not billed. That is today's exposure, not a new one.
- **The settle log's retention is 7 days,** where the main design says 31.
  Step 6 raises it first.

## 7. Not in this plan

AWS and Azure, new accounts, strictly capped keys, several billing regions
for one customer, our own monitoring traffic (§2), and any change to what a
customer is charged.
