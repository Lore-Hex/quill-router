# Fast admission and batched settlement

Status: **approved by Joseph on 2026-10-03 (v25). Admission is built and
live; settlement is not.** The leases are granted to every eligible GCP
workspace (`fast-admission-widening.md`), and the Go edge answers the
cohort's authorizes itself (E2 of `fast-admission-enclave-direct.md`). Settle,
the request records and stream heartbeats still go through Python, with
Spanner commits per request (E3 and E4 there are not built). v8 changed
direction to regional leases, Joseph's choice (§2). Codex and Fable reviewed
v1-v25 (§11) and both accepted v25. v26 to v41 add §4.13, how this fits with
the work in flight on the same path, and §5.1, the TLA+ specs that are
model-checked before the code is written. They also changed rules the
approval covered, all merged in #1503:

- how a lease takes an overrun (§4.2, v33 to v38: the shortfall rule, the
  buffer, `pending` and the lease's one order);
- which requests are the first cohort (§4.11);
- a stream's hold is released before its first heartbeat only if no
  heartbeat was issued, not if none was accepted (§4.5, v32);
- an owner that cannot publish for longer than the expiry window stops
  renewing (§4.2, v33);
- the auditor creates a key row that is missing instead of failing the
  lease's commit (§4.6, v27);
- every fast-path charge is priced from the envelope (§4.4), which §9 leaves
  to Joseph.

v42 states rules the approved text left unsaid, which writing
`LeaseLifecycle` showed the lease needs (§4.2, §4.3): an owner process uses
only the leases it was granted, takes a new epoch each time it starts, and
is never given a lease back by a late answer; a forced exit stops admitting
before it lists its holds; and the owner's draining write is conditional.

v43 changes no rule. It fits two documents that landed on 2026-10-06 into
§4.13: the async settle design (#1545), which shortens the synchronous
path's settle and leaves leased requests out, and the frozen billing
snapshot (#1390), a pricing contract the compiled service can share with
Python and the enclave.

v44 states the rule that writing `AuditorCommit` showed §4.8 needs, once:
everything a member writes for a lease, its commit, a reap, the close, a
gap's stop and an audit's alert, is conditional on the commit version it
read, and a refusal of any of them means it drops what it applied and
re-reads. With many leases
in one transaction, a statement that matched no row is that lease's
refusal.

All five specs, `TerminalOrder`, `LeaseLifecycle`, `CreditDebt`,
`AuditorCommit` and `KeyCapFence`, and the tools that check every spec's
mutants and guards are written (#1515, #1533, #1549, #1560 and #1561).

This is the plan for reaching 100T tokens a month without spending the routing
margin on the billing database, and for taking the control plane out of request
latency.

## 1. Why

**The volume.** September was about 20B tokens. At 3 to 10 times a month,
100T arrives between January and May 2027.

| At 100T tokens a month | Value |
|---|---|
| Generations (about 1,150 tokens each) | about 87B a month, 33,000 a second on average |
| Revenue at about $1 per million tokens | about $100M a month |
| Routing margin at 5% | about $5M a month, about $0.0000575 per generation |
| Spanner at the 2026-10-01 cost per generation ($0.00009) | about $7.8M a month |

**The per-request path today.** The attested gateway (`quill-cloud-proxy`, Go)
calls the Python control plane synchronously. Every cloud's gateway bills
through `https://trustedrouter.com` alone. Each call is one or more multi-region
Spanner transactions:

- `POST /internal/gateway/authorize`: one atomic transaction
  (`authorize_atomic`). It claims the idempotency scope through a unique index,
  holds credit and the key limit, and writes the reservation and authorization
  rows.
- Stage D heartbeats while a stream runs. Every workspace is in the cohort in
  production. The gateway sends one when the provider's first byte arrives,
  before relaying it, then one every 10 s or 256 output tokens. Each records
  the delivered usage and renews the reservation. Nothing is charged until
  settle, or until the reaper books the last snapshot of a request whose
  gateway never settled.
- `POST /internal/gateway/settle`: one commit on the success path since #1465.
  It books the actual cost, releases the holds, pays app owners, and writes the
  generation record and analytics intent. When that commit is declined, a
  durable intent is written first.

| Measured | Value |
|---|---|
| Spanner commits per generation, 2026-10-01 | 4.3, before #1464 and #1465 removed about two |
| Authorize p50, us-central1 | 0.155 s |
| Authorize p50, europe-west4 | about 1.6 s (cross-Atlantic Spanner, structural) |
| Settle p90 | 3.1 s (four serial commits; #1465 made it one on the success path) |
| Settle p50 by control-plane region, 2026-10-04 | 111 ms in us-central1, 272 ms in us-east4, 697 ms in europe-west4 (`settle-one-read.md`) |
| Settles that overrun their estimate | 12.2%; $45.57 a day; 96% of overrun dollars in 0.7% of settles |

## 2. Decisions

**Made by Joseph, 2026-10-02:**

- **Regional leases.** Each admission node holds a reserved slice of a
  workspace's budget, admits in memory, and settles in batches. This supersedes
  the earlier rule against regional leases for general users, for this design.
  The target is under about 10 ms of request overhead.
- A compiled admission and settle service, not Python, in Go like the gateway.
- An L4 load balancer in front of the gateways (§4.12).
- No Spanner committed-use discounts.
- Shard ClickHouse later.

**Considered and rejected (versions 1-7, §11):**

| Store per request | Why not |
|---|---|
| A TigerBeetle cluster per region | **Storage:** a transfer is never deleted (about 16 TiB per 40B transfers), so a busy region would rotate clusters every one to three weeks. **Maturity:** the largest disclosed production volume is about 39 transactions a second; we need about 33,000 requests a second. **Review:** seven rounds kept finding subtle state-machine issues. |
| A regional Spanner database per region | **Latency:** about 10-20 ms p50, which misses the target. **Cost:** still a commit per request. |

**What the industry does.** We found no published system that writes to a
globally consistent ledger on every request at this rate to enforce spend.
The common patterns are:

- pre-authorized quota held at the edge;
- local counters or token buckets, refilled centrally;
- reconciliation in batches;
- overspend bounded by what is outstanding (§7).

**A reversal to be explicit about.** `billing-typed-counters.md` §2 rejected
leases, because they demote Spanner from system of record for in-flight spend.
This design accepts that, bounded:

- Spanner stays the system of record for balances, payments, debt and pauses.
- A lease is money Spanner has already reserved.
- Per-request truth is the durable settle log (§4.9), and every lease
  reconciles against it (§4.8).

## 3. Targets

1. **Latency at the gateway,** from sending authorize to holding a routing
   decision and a hold: p50 under 5 ms, p90 under 10 ms. Admission is in
   memory; what remains is the hop to the owner (§4.3) and the boot-signature
   check. This is read from the enclave's `request_end` log, on requests
   that were authorized, and authorized once. `authorize_ms` is the time a
   request spent in authorize: each call, with its retries and the waits
   between them, added up over the calls the request makes, in whole
   milliseconds (quill-cloud-proxy #389). It includes signing the request
   and decoding the answer, so it reads a little high. `settle_ms` is not a
   settle's latency: it leaves out settle time that overlaps the provider
   call, and a settle that ends after the request. A stream's first
   heartbeat, which holds its first byte, has no field: it comes after
   `ttfb_ms` is taken and counts inside `upstream_ms`.
2. **Billing-database commits grow with active leases, not with requests,**
   apart from the overruns a lease cannot absorb (§6).
3. **No charge lost and none booked twice** (`durable-settle-outbox.md`):
   - a request that ran is never released free;
   - a request that never ran is never charged;
   - a refunded request costs nothing.
4. **Spending is bounded by money reserved in leases,** plus the windows §5
   names.
5. **Every step can be switched off** per workspace, region and cloud.

## 4. Design

### 4.1 Shape

Per GCP region:

- **Admission service.** Go, and the front door for every request of a
  fast-path workspace.
  - Each workspace (or workspace shard, §4.3) has one owner node, chosen by
    consistent hashing.
  - The owner holds the workspace's lease and every open hold in memory.
  - Gateways on AWS and Azure use the nearest GCP region.
- **Spanner,** unchanged as the system of record. Leases are rows there,
  granted, renewed and booked off the request path.
- **Settle log.** A Pub/Sub topic with one ordering key per lease, written
  through the lease's region's locational endpoint.
  - Pub/Sub delivers one key's messages in the order it receives them, from
    any publisher in that region.
  - Its records carry money fields only: about 250 bytes each, about 1 KB per
    generation with its heartbeats. Each key is limited to 1 MBps, about
    1,000 generations a second, which sets the shard count of the hottest
    workspaces (§4.3, §6).
  - Each request's full record goes to a second, unordered topic, keyed by
    authorization. Its settle record carries the full record's digest.
  - Every settle, refund, heartbeat and reap record is published before it is
    acknowledged.
  - Subscriptions keep unacknowledged messages for up to 31 days, Pub/Sub's
    maximum, and an archive subscription copies the records to Cloud
    Storage. The archive's lag bounds what a lost subscription can lose
    (§4.8).
- **Lease auditor.** A consumer group on each region's settle log, and the
  only writer of lease consumption to Spanner (§4.8). It applies each lease's
  records in log order, books them, writes the request records (§4.9), audits
  the owners, and drains the leases of owners that stopped.

Python keeps routing policy and everything off the hot path.

### 4.2 Leases

A lease is an amount L of a workspace's balance, reserved in Spanner for one
owner. Its row records:

- the workspace, region and shard;
- the owner node and its ownership epoch. A process takes a new epoch each
  time it starts, so an epoch names one process;
- L, and its allocation over donor credit shards;
- its state: open, draining or closed;
- an expiry, which each renewal extends, and whether renewal is revoked;
- what the auditor has booked against it, and how far it has applied the
  lease's log.

**Consumption and allocation.**

- A lease's allocation starts at L, spread over its donor shards. Returns
  lower it, donor by donor, and a shortfall raises it (below).
- Its consumption is everything booked against it. It does not pass the
  allocation: a charge the lease has no room for raises the allocation first.
- Its remaining allocation is what it still holds in `reserved`: per donor,
  the allocation minus the consumption booked there, never below zero.
  Consumption is booked to the first donor first, and returns come from the
  last donor first.
- Releases, the identity and the allowance use the remaining allocation.
  Consumption that still found the allocation too small when it was booked
  is a fault: the auditor books it as usage (§4.7) and alerts.
- `release_credit`'s guard checks a shard's whole `reserved`, which includes
  other leases and holds, so it cannot catch one lease releasing too much.
  The auditor's stored per-donor allocation is that check.

**Granting** is one Spanner transaction, never on the request path:

- It reads the workspace's leases under the workspace's range lock, as the
  pilot did, so two regions' grants cannot both pass the check.
- It refuses a grant that would take the workspace's exposure above the trust
  tier's allowance. The exposure is the remaining allocation of its open
  leases and of its draining ones, summed lease by lease. A lease's remaining
  allocation is never below zero, so one lease's shortfall is never set
  against another's capacity. It is also never less than the lease's open
  holds, which the shortfall rule below is for. A draining lease counts only
  its open holds' estimates once an applied final checkpoint or a complete
  hand-off (§4.8) has listed them all.
- It is refused unless the workspace is at the trust tier that allows leases
  (§4.11).
- It leaves a floor of headroom outside leases (§4.7).
- The allowance is per workspace, across regions and shards. The carding
  incident of 2026-08 is why.
- It checks the workspace's headroom as the signed sum over its credit
  shards, so debt counts.
- It adds L to `reserved` on donor shards with enough headroom, and records
  the allocation (matched allocation, §4.7).
- It writes the lease row, with the workspace's key-status version (§4.6).

**The owner keeps, in memory:**

| Value | Meaning |
|---|---|
| `held` | the sum of the estimates of open holds |
| `consumed` | the sum of charges booked since the lease began, by settles and reaps |
| `remaining` | the allocation `− consumed − held` |
| `pending` | what decided terminals have freed whose publishes are not yet acknowledged |

- The allocation is L, less what the owner has returned, plus the lease's
  shortfall and the raises of the drain-log rows it has adopted (below).
- **A lease has one order.** Deciding a terminal, giving its record the
  lease's next sequence number (below) and moving the owner's books are one
  step, under the lease's lock. The per-authorization lock (§4.5) decides
  which terminal wins; the lease's lock orders the winners. Records are
  published in that order on the lease's ordering key, and one that fails
  holds back every record after it (§4.5).
  - So the log always holds a prefix of what the owner has decided: a later
    terminal is never stored without the earlier ones.
  - And a checkpoint's `consumed` is exactly the terminals with lower
    numbers.
  - Everything that reads or moves the books takes that lock: an admission,
    a heartbeat's record, a checkpoint, a return. An admission that read
    `free` between a terminal's two updates would admit against room the
    log has not given.
  - A settle's step begins after its full request record's publish is
    acknowledged (§4.9), so that a settle waiting on the record topic holds
    back no other record. The step ends with the record handed to the
    ordering key's queue, still under the lock, so that number n + 1 is
    never handed over before n. Nothing waits under the lease's lock: the
    wait for the publish's acknowledgement comes after it is released.
- **Room a terminal frees is let again only once its publish is
  acknowledged.** The owner takes a terminal's charge into its books when
  it decides it, since the record has to carry the shortfall total (below).
  What a terminal frees, when its charge is below its estimate, stays in
  `pending` until its publish is acknowledged; an overrun frees nothing and
  adds nothing to `pending`.
  - An owner that died with a decided terminal unpublished would otherwise
    have admitted against room the log never gave it. The hold's settle then
    arrives through the drain log at its full charge, and the lease books
    more than it was allocated.
  - A later terminal's overrun may use that room before the acknowledgement.
    That is safe because of the order: its record is stored only if the
    earlier one is.
- **Room for overruns.** A lease that fills to its last hold turns every
  overrun into a shortfall (below), and each of those into a Spanner write.
  So the owner keeps a buffer under each lease: what its open holds are
  expected to overrun by. Shadow's figures of bill against hold give it, by
  endpoint and by the request's shape: whether it names a limit, and
  whether it asks for reasoning (§4.13, §8, §9). A stream's hold counts
  toward the buffer from its first heartbeat, since until then it may never
  run (§4.5). A lease's `free` is `remaining` less `pending` and less that
  buffer, and four rules read it:
  - admission needs `free` to be at least e, with the new hold's own buffer
    counted. Below that the owner uses its next lease, or answers as §4.4
    says for a short lease;
  - the low-water mark is measured on `free` with `pending` put back. Room
    that is only waiting for an acknowledgement is not a reason to ask for
    another lease, whose first records would wait on the same topic;
  - a top-up is sized to carry the buffer of the holds it expects;
  - a return gives back `free` when it is positive, and nothing otherwise.

  The buffer changes no hold: e, the cap and the stream's end are what they
  were. It is there for load, not for safety. No invariant reads it. With no
  buffer every rule below is as correct, and costs a write for each overrun
  that finds its lease without room.
- A settle moves an estimate e out of `held` and the actual a into `consumed`.
  A refund moves e out of `held` and nothing into `consumed`. A reap moves e
  out of `held` and the last accepted heartbeat's running charge into
  `consumed` (§4.5), and a release moves e out of `held` and nothing into
  `consumed`. So `consumed` is defined for every terminal the checkpoint audit
  sums.
- `remaining` is never negative. A lease absorbs an overrun it has room for:
  that is consumption like any other.

**A shortfall is reserved with the record that books it, and sooner where
its writer can.** A terminal that charges more than the lease has room for
would leave the lease's other open holds with nothing reserved behind them,
and Spanner with headroom that is already spent. The first never happens.
The second is closed as fast as each writer can close it:

- **The auditor keeps the identity.** When a terminal would take `remaining`
  below zero, the owner adds the difference to the lease's shortfall, a
  running total, and its allocation rises by as much. Every terminal record
  carries the total as its owner had it after that terminal. In the commit
  that books a record, the auditor first raises the stored total to the
  record's. It sets the lease row's total to the larger of the two, and adds
  what it rose by to the lease's allocation and to `reserved` on its first
  donor shard, whatever that shard's headroom, under §4.7's rules for a
  write that leaves a shard negative.
  - So the stored allocation less the consumption booked is never less than
    the holds the owner has open, before a record is applied as well as
    after. Until a terminal is booked, nothing of it has left that
    difference. When it is booked its shortfall goes in first, and that is
    whatever its charge takes beyond the lease's room.
  - Each checkpoint record carries the owner's open holds (above). When it
    applies one, the auditor checks that the stored allocation less the
    consumption booked is at least that sum. A difference means the owner
    under-reported its shortfall: a fault, as in §4.8's audit.
- **The owner tells Spanner sooner.** The auditor's commit can be seconds
  behind (§4.8), and until it lands Spanner's headroom counts the shortfall
  as unspent. So the owner stores the new total itself as soon as it has
  decided the terminal, in the same larger-of write.
  - It does not wait for that write. The terminal is published and answered
    like any other. A settle is never held for Spanner's sake, and the
    lease's records keep their order (§4.5).
  - One such write is in flight for a lease at a time. A shortfall that
    arises meanwhile waits for it, and the next write carries the total as
    it then stands. The owner retries a write until it lands, past its
    cutoff if need be, or until Spanner refuses it: the lease has closed, or
    the epoch is no longer its own. A repeat, or a write that lands after
    the auditor's, changes nothing, and a return the auditor applies in
    between is not undone.
  - It is conditional on the owner's epoch and on the lease not being
    closed. A draining lease takes it: its reservation is still held, and
    close releases whatever the raise added.
  - When it does not land, because the owner died or cannot reach Spanner,
    the auditor's commit is what stores the total.
- **A front door reserves in its append.** A terminal it takes for the drain
  log (§4.5) is not seen by an owner. If the charge is above the hold's
  estimate, which the terminal's envelope carries, the authorization's first
  row in this lease's drain log raises the lease's allocation and `reserved`
  by the difference, in the same transaction as the row and under the same
  condition, that the lease is not closed. So no raise exists without its
  row, and none lands on a closed lease. A later row for the same
  authorization raises nothing, because the first row in the log's order wins.
  - It takes the worst case, that the lease had no room. An owner that later
    adopts the row counts the raise as allocation: the row carries the
    charge and the estimate. So it does not reserve for the row again, and
    it returns what it does not use.
  - The append follows the full record's publish (§4.9), which has the
    deadline an owner's publish has (§4.5). If either fails, the answer is
    an error and the gateway retries the settle.
  - Today a settle whose booking is declined leaves a durable intent in
    Spanner and is answered, and its overrun reaches the balance when the
    outbox finalizes it. The append is the fast path's durable intent. It
    reserves the overrun in the transaction that records it, and it needs
    the record topic as well as Spanner. A settle that leaves neither a
    booking nor an intent is retried from the gateway's queue on both
    paths, and one the gateway gives up on is §4.8's loss on both.
- **Every writer changes these columns by arithmetic inside its own
  transaction.** The owner's, the front door's and the reap's raises, and
  the auditor's bookings and returns, each read the row and write the
  difference. None stores a figure it computed from an earlier read. A
  raise does not advance the auditor's commit version (§4.8), so it neither
  fails a member's commit nor is lost under it.
- **The auditor's reap reserves in its own transaction.** It charges a
  heartbeat's running charge, which is capped at the hold's ceiling (§4.8):
  the hold itself, or for a stream a spend ceiling above it, the request's
  estimate where the hold is its credit reservation
  (`fast-admission-streams.md` §12). If the charge is above the hold's
  estimate, the reap raises the lease's allocation, its first donor's and
  that shard's `reserved` by the difference, in the transaction that writes
  its drain-log row and under the same conditions, as a front door's append
  does, and the row keeps the raise.
  - So `door_raised` is every drain-log row's raise, a reap's included, and
    the lease's accounting is unchanged.
  - An owner's reap above the hold needs nothing more: its record carries
    the shortfall total, as a settle's does.

Two things follow, and §4.13 rests on both:

- **A lease's remaining allocation in Spanner is never less than its open
  holds.** Open is meant in the log's sense: every hold whose terminal the
  log does not hold, whatever prefix of the owner's records that turns out
  to be. A hold whose terminal is stored and not yet booked is not open,
  and its charge, less the shortfall its record carries, is still inside
  the stored allocation. The same goes for a row in a draining lease's
  drain log, whose append or reap has made its raise already. So the claim
  holds with everything stored counted as booked, too: the charges and
  returns come out, and the shortfall their records carry goes in. Three
  rules give it: the raises of the auditor's commit, a front door's append
  and a reap, each in the transaction that books the charge or stores its
  row; the lease's one order; and `pending`. The owner's own write is not
  needed for it.
- **Spanner's headroom counts an overrun that a lease had no room for:**
  - an owner's, within one write of the owner deciding it, or two when a
    write for the lease was already in flight;
  - or when the auditor books its record, if the owner's write did not
    land;
  - a front door's, with the append that records it, which follows its
    record's publish;
  - a reap's, with the drain-log row that records it.

  Grants and Python's own reservations read that headroom. Until one of
  those writes lands they read it too high, by the overrun.

**Renewals** are the only Spanner writes an owner makes on a schedule. The
other is a shortfall write (above).

- Every few seconds, idle or not, the owner extends each lease's expiry.
- The write is conditional on the lease being open and not revoked, and on
  the owner's epoch.
- In a batch, each lease is its own conditional statement. One that changes
  no row means the lease was revoked, is no longer open, is another owner's or
  is past the longest age that a lease is renewed at. The owner stops using it:
  at once, or, where its own copy of the switch has the workspace off, at its
  cutoff, serving until then what it admitted.
- The owner takes a lease's new expiry from the write's answer, never from
  its own clock, and only for a lease it still holds. Nothing waits for an
  answer, so one can arrive after the owner has marked the lease draining or
  let it go. It then changes nothing: an answer never brings a lease back
  into the owner's memory. A handler that created the lease it did not find
  would let the owner admit under a lease it had itself marked draining.
- A renewal that is applied twice, or after its process has died, extends
  the expiry of an open, unrevoked lease as the first did. It does nothing
  else.
- Each record the owner publishes carries the lease's next **owner sequence
  number**, assigned when the record is decided, under the lease's lock
  (above). A retry republishes the same record with the same number, so a
  duplicate is recognizable.
- With each renewal, the owner publishes a **checkpoint record** under the
  lease:
  - its cumulative `consumed`, over the terminals with lower sequence
    numbers;
  - its open holds' count, sum and latest end of life;
  - the key-status version it applies, and its open holds of any key being
    moved (§4.6).

**The cutoff.** The owner admits under a lease, decides its holds' outcomes
(§4.5), and issues publishes for it, only while its own clock is before the
lease's expiry minus a skew allowance.

- It reads the clock after recording a hold, and undoes the hold if the
  cutoff has passed.
- After the cutoff it issues no new publish for the lease. Its heartbeats get
  `retry`. It answers a terminal `past_cutoff`, and the front door appends
  that terminal to the drain log at once (§4.5).
- If a renewal then succeeds before the lease drains, the owner adopts its
  drain log before it admits or decides anything again.
- A renewal that keeps failing lets the lease reach its cutoff. The owner then
  stops admitting under it (§4.4).
- An owner whose publishes for a lease have failed for longer than the expiry
  window stops renewing that lease. Otherwise a hold whose first heartbeat
  was issued and never stored could neither be released (§4.5) nor reaped,
  since the reap could not be published either, for as long as the owner
  lived. The lease then expires and drains, and the hold ends at its close
  (§4.8).
  - The cost is a stream that was still waiting for its provider's first
    byte when publishes came back: its lease is draining by then, and its
    first heartbeat is refused. Streams that had already heartbeated ended
    sooner anyway, at their next heartbeat's five-second budget (§4.5).
- The expiry is Spanner's time and the cutoff the owner's, so clock steps
  must stay within the skew allowance (§5).

**Top-ups and closing:**

- When `free`, with `pending` put back, falls below a low-water mark, the
  owner asks for another lease.
  - At most one request is outstanding per workspace-region-shard, with a
    cooldown.
  - The amount is the recent rate of charges times a horizon, plus the
    estimates and the buffer of the holds expected in flight at that rate,
    within the allowance. A lease sized by charges alone could not hold the
    requests that produce them: a request that names no limit is held at a
    fraction of what it is expected to bill (§4.13).
- An owner stops admitting under a lease when the lease goes idle or reaches
  its maximum life, or when the workspace is paused.
  - It returns the lease's `free` in its next checkpoint record, when that
    is positive: what the lease holds beyond its open holds and their
    buffer. Returning the buffer too would make each of those holds'
    ordinary overruns a shortfall write. A lease whose overruns have used
    its buffer returns nothing. When the auditor applies that record, it
    releases the amount from the donors, last donor first, and lowers the
    allocation by it there.
  - It keeps serving the lease's holds. Once none is open, it publishes a
    final checkpoint record. It then marks the lease draining, in a write
    conditional on the lease being open and on its epoch, and lets the
    lease go. A write that changes no row means the lease is no longer
    open: the auditor marked it first, or an earlier try of the same write
    landed and its answer was lost.
  - The auditor then finishes the lease (§4.8).
- **Retiring.** An owner leaving in a deploy stops admitting, keeps serving
  and renewing its leases until their holds end (at most 2 h 20 min), then
  finishes them as above.
  - The hash ring marks it leaving, so new admissions route to the new owner
    while requests bound by an envelope still reach the old one.
  - This is a hard requirement on the admission service's deploys, like the
    gateways' retirement in §4.12. Old and new owners overlap for up to
    2 h 20 min, so capacity doubles during a deploy.
  - Meanwhile each shard carries the old lease's open holds and their
    buffer, and the new lease's L, against the allowance. Small tiers'
    allowances must admit two
    leases per shard, or successor grants answer 503 until the old lease's
    return is applied.
  - A deploy that stops processes sooner turns every deploy into forced exits,
    which cut streams.
- **A forced exit.** An owner that must exit sooner stops admitting. It then
  publishes its open holds in hand-off records (authorization, estimate,
  deadline and last snapshot, chunked under the message limit), then a
  manifest: the number of chunks, a digest of their holds, and the sequence
  numbers they used. It then stops deciding and marks its leases draining,
  by the same conditional write.
  - It stops admitting first because the chunks list the holds that were
    open when they were cut. A hold admitted later is in none of them, and
    a lease that closed on the manifest (§4.8) would close over it.
- The maximum life bounds the winners the auditor stores for a lease.

### 4.3 Ownership

- **Routing.** The front door hashes the workspace (and shard) to an owner and
  forwards the request to it, a hop of about 0.5 ms in the same region.
- **Shards.** A workspace that is hot enough is split into K shards.
  - K is recorded with the workspace.
  - Each shard has its own lease and owner.
  - A request picks a shard by its own hash.
  - One workspace carried 74% of all tokens to date, so this is needed from
    the start.
  - K is also set by the 1 MBps limit on a lease's ordering key: about 25
    to 30 for the hottest workspace at 100T (§6).
- **Correctness does not depend on exclusive ownership.** Each lease is
  separately reserved money.
  - If a membership change briefly lets two nodes act as owner, each holds its
    own lease. Neither can spend the other's.
  - The cost is a little extra reservation for a while.
- **A process uses only the leases it was granted.** It starts with none,
  and is granted new ones (§4.8).
  - It does not read its node's leases back from Spanner.
  - The node's address outlives a process, so requests for a dead process's
    leases reach its successor. It answers one that names a lease it does
    not hold as an owner past its cutoff does (§4.2): a terminal gets
    `past_cutoff` and goes to the drain log, and a heartbeat gets `retry`.
    It never takes the lease up: it neither admits under it nor publishes
    a record for it. Its predecessor's last record, had it published one,
    would list none of the predecessor's holds, and the auditor would
    close the lease over them.
  - This is Invariant 6, and only the owner's code can keep it. The epoch
    condition on an owner's writes (§4.2) keeps a process that broke it from
    renewing or draining the lease. It does not keep that process from
    admitting in memory until the cutoff of the expiry it read.
- **Requests carry their lease.** Heartbeats, settles and refunds go to the
  owner and lease named in the authorization's signed envelope.
  - While the lease is open, only its owner publishes its records to the log.
  - If the owner cannot be reached, or answers `past_cutoff`, a terminal goes
    to the lease's drain log at once (§4.5), and the front door answers
    `recorded`, or `settled` when the authorization already had a row and
    its winner's record is written. A heartbeat it cannot deliver gets
    `retry`, which stops the stream; the stream then settles, into the drain
    log if need be.
  - For a terminal, a front door that cannot reach an owner first tries a peer
    front door. A heartbeat tries a peer only within a sub-second cap, since
    its own budget is 5 seconds. A front door that cannot reach several owners
    leaves the ring, so a partitioned front door does not route a healthy
    owner's terminals into Spanner.
  - A front door that keeps failing to reach an owner can revoke the lease's
    renewal in Spanner. The lease then expires, and the log takes over
    (§4.8). Revocations are rate-limited per lease and per front door, so one
    flapping link cannot drain the fleet's leases.
- **Keyed requests** (an `Idempotency-Key`) stay on today's synchronous path
  at first. Python's unique index already owns their exactly-once rule.
- **Unkeyed requests** get a scope for one gateway invocation, keyed by the
  enclave's `invocation_nonce`.
  - This is new. Today Python mints a fresh UUID for each authorize that
    presents no key (`routes/internal/gateway.py`).
  - The owner remembers each invocation's answer until the hold closes, so a
    retry of a lost authorize response gets the same answer.
  - If the owner died between the two, the retry is admitted afresh under
    another lease. The earlier hold is never settled, because the gateway
    acts on one answer. It ends uncharged when its lease drains.
- **Python stays bounded without knowing about leases.** Leases are in
  `reserved`, which synchronous reservations cannot use.

### 4.4 Authorize

1. Verify the boot signature and the accepted image digest, against caches with
   a maximum age.
2. Evaluate the compiled routing snapshot (§4.10) and compute the estimate e
   (the spend ceiling: the priciest candidate's price of the prompt estimate
   and the output budget, `max_tokens`, else `max_completion_tokens`, else
   `max_output_tokens`, else 512) and the reservation r (the same price at
   most `HOLD_OUTPUT_TOKENS`, 16,384, output tokens). They are what Python
   computes today, so a hold is the same amount on both paths (§4.13).
3. At the owner, check the workspace's state from a cache with a short maximum
   age (pause, trust, revocation), and that the lease still admits, which debt
   ends (§4.7). Then hold r against the lease; e
   is the ceiling the rows carry and Python's Stage D heartbeat cuts a
   stream at. The owner's heartbeat bounds a running charge by the lease's
   hold, r, so a stream admitted under a lease would be cut at r: both
   front doors lease a stream only while its reservation is its estimate
   (`stream.hold`) until an admission carries e beside r.
4. Answer with a **signed envelope** that the gateway echoes on heartbeat,
   settle and refund:
   - the authorization ID `A` and the generation ID;
   - the owner node and the lease;
   - the frozen candidates, prices, fees and app terms, which every charge
     for the request is priced from (§4.13);
   - the snapshot version and the boot binding;
   - the hold, its deadline rule and its end of life;
   - the `stage_d` payload Python's answer carries today (eligibility, the
     candidate prices and the cap), decided by today's rule (§4.11). The
     enclave heartbeats a stream only when it is there.

   The end of life is absolute, from the owner's clock at admission. The
   gateway ends the stream at the earlier of it and its own 2 h 15 min.

**A warm fast authorization reads and writes no store:** its workspace is
eligible, its caches are fresh and its lease has room. A cold cache reads
Spanner, and heartbeats and terminals write Pub/Sub synchronously. A streaming
request's first heartbeat then waits for its publish, as it waits for a
Spanner commit today.

**When the lease is short:**

- The owner asks for a top-up.
- **A sharded workspace** tries one other shard's owner, then gets 503 with
  `Retry-After`. It never falls back to the synchronous path. One shard's
  share of the hottest workspace, on one credit row, is the pilot's grant
  storm (§7).
- **An unsharded workspace's** unkeyed request takes the synchronous path,
  behind a per-workspace concurrency cap and the breaker in §7.
- 402 comes only when the workspace's balance cannot cover e. When the balance
  covers e but the headroom outside leases does not, Python answers 503 with
  `Retry-After`. This needs a Python change: today an insufficient-credit
  reservation is answered 402.
  - The change covers the insufficient-credit precheck too
    (`credit_exhaustion_precheck`, #1461). It reads the same headroom,
    `total_credits − total_usage − reserved`, and remembers an exhausted
    workspace per process, so a balance held in leases would look exhausted
    to it.
  - A wrong 402 is also cached downstream. After an `insufficient_credits`
    402 from authorize, the enclave answers a repeat of the same request from
    the same credential from memory, for 5 seconds by default
    (`billing_backoff.go`; requests with an idempotency key bypass it). A 503
    is not cached.

### 4.5 One authorization

**Who decides.** For each authorization `A`, the first terminal (settle,
refund or reap) in its lease's order wins: the owner's records by their
sequence numbers, then the lease's drain log (below). The owner, the auditor
and the request records all follow that rule.

- While the lease is open, its owner is the only publisher of its records.
  - It handles `A`'s heartbeats and terminals under a per-`A` lock.
  - It publishes only the winner, and answers after the publish is
    acknowledged.
  - Its records take their numbers, and are published, in one order per
    lease (§4.2). So its memory follows log order.
  - If a publish fails, it resumes the paused ordering key and republishes
    the same records, with the same sequence numbers, before anything new.
    Until a publish succeeds again it admits nothing new under the lease:
    every new stream's first heartbeat would fail, and each would hold its
    estimate for 2 hours (below). It keeps renewing and adopting meanwhile,
    for up to the expiry window (§4.2); a terminal it cannot publish is
    answered with an error, and the gateway retries it as today.
  - Its publishes are bounded by a deadline shorter than the reaper's grace
    minus twice the skew allowance. The deadline covers the request and the
    client library's queued retries, not only the caller's wait. A republish
    after a failure is issued before the cutoff too, so every owner publish
    is received by the cutoff plus the deadline, which is what the fence time
    allows for (§4.8).
  - A publish that timed out can still be stored later. So the auditor does
    not rely on the deadline alone: a draining lease stores an owner boundary
    (§4.8), and an owner record beyond it is ignored.
- The owner answers a later terminal for `A` with the winner's outcome, and
  does not publish it. It charges nothing.
- An answer that depends on the owner's decision is given only if the publish
  was acknowledged before the owner's cutoff.
  - Otherwise the answer is `recorded`, and the lease's order decides.
  - The gateway needs only to know that the record is durable.
  - On the wire `recorded` is today's `intent_durable` answer, which the
    enclave already knows (`DispositionIntentDurable` in `stage_d.go`): not
    settled, not already settled, the outcome pending, and no generation to
    broadcast. Python's answers of that shape are the reference for its
    bytes (`settle_response_intent_durable.json` and
    `refund_response_intent_durable.json` in `tests/fixtures/stage_d/`).
  - Withholding the generation has the effects it has today for a durable
    intent: the enclave broadcasts no content for the request, puts no
    generation ID in the response's routing metadata, and logs the settle
    as deferred. After an owner's crash that is the first drain-log row of
    each authorization of its leases, and a later one until the winner's
    record is written.
  - The enclave cannot count a `recorded` settle that later loses to a reap,
    so that loss count comes from the auditor.
  - It carries its record's cost, model, provider and usage type, as
    Python's does since #1521 (§4.13). That cost is this terminal's, not the
    winner's. If an earlier reap wins, the request is charged the reap, as
    it is today when a reap wins over a settle's durable intent.
- **The drain log.** A terminal the owner does not take goes to the lease's
  drain log, a Spanner table. A front door appends it, with its money fields
  and its full record's digest, when the owner cannot be reached or once the
  lease is draining. It then answers `recorded`, or `settled` when the
  authorization already had a row and its winner's record is written.
  - Rows are keyed by lease, authorization and record ID, and ordered by
    their Spanner commit timestamp, then record ID. Appends have no per-lease
    counter row, so a crashed owner's streams all settling at once do not queue
    on one row; two appends of one authorization at once are ordered by their
    commits. The exception is an authorization's first row when its charge is
    above its hold: that append also raises the allocation of the lease and of
    its first donor, and that donor's credit shard's `reserved` (§4.2), so
    those appends, for about one settle in eight today, do meet on three rows.
  - A lease's terminals have one order: the owner's records by their
    sequence numbers, then the drain log. The first terminal for an
    authorization in that order wins. Reaps of a draining lease are
    appended to the drain log too (§4.8).
  - **Adoption.** At every renewal the owner reads its lease's drain log for
    its open holds. The read is read-only and outside the renewal's
    transaction, with a cursor on commit timestamp, so it stays small and
    takes no locks the appends would wait on. A front door that appends also
    tells the owner, best-effort; the notice only prompts a read. The reaper
    reads a hold's rows again before reaping it, as the backstop.
  - Adoption goes through the same per-`A` lock and winner check as a terminal
    that reaches the owner directly, so a hold already decided is not
    decided again. The owner adopts the first row for a hold, by commit
    timestamp then record ID, and publishes it as its own record, carrying
    that row's record ID. So the auditor recognizes the drain-log copy by
    identity, as well as by authorization.
  - An append is conditional, in its own transaction, on the lease not being
    closed. A refused append is answered as today's
    `_already_settled_gateway_data` answers an authorization that is already
    terminal, field for field (cost, disposition, outcome):
    - from A's stored winner. Winners are kept at least 7 days after the
      lease closes, longer than the enclave's queue can hold a settle (§4.8).
      A kept lease that the auditor closed, with no winner for A, released
      A's hold uncharged at close, and the answer says so, as `released`. A
      lease an operator closed because its records were beyond recovery
      (§4.8) answers `pending` instead, since the request may have run;
    - after that, from the authorization's written records (§4.9);
    - when neither has a winner, as today's helper answers an outcome it
      cannot establish: `pending`, never released. A missing record is never
      read as a refund. A `pending` answer is `already_settled` without
      `settled`, so it ends the enclave's retries, and the enclave logs a lost
      charge even when the charge is booked and only its record awaits
      rebuilding. That is intended; the loss metric is read with it in mind.

    That is a 200, which ends the enclave's retries; `stageDDispositionLost`
    then counts a loss only for a reap or a release. A 409 would not end
    them: the queue retries any error.
  - A row-deletion policy removes a lease's rows after it closes. The drain
    log lives in the multi-region database, with the leases.
  - Appends happen only when an owner is unreachable, has stopped or is past
    its cutoff, so one Spanner transaction per terminal there is affordable.
  - A heartbeat for a draining lease is refused with 409 and a new reason,
    `lease_draining`. Nothing renews a hold whose owner has stopped.
  - The enclave's handling, at quill-cloud-proxy `a06050f`:
    - A heartbeat gets three attempts, the later two on a 502, 503 or 504,
      within its 5-second budget (`authorizeRetry`, from the `Heartbeat` call
      in `internal/trustedrouter/stage_d.go`). A 409 is not retried.
    - If the heartbeat still fails, the stream ends (`sendHeartbeatLocked` and
      `markHeartbeatLostLocked` in `cmd/enclave/stage_d.go`). The enclave then
      sends a settle with the usage it delivered, not a refund (`BeforeTerminal`
      in `main.go`). A settle that fails goes to its in-memory retry queue
      (`settlementRetries`).
    - The first heartbeat is the exception. If it fails, before any byte
      reaches the client, the enclave answers 503 and sends no settle
      (`main.go`). Nothing was delivered, and the hold ends at its deadline.
  - So refusing a draining lease's heartbeats needs no enclave change beyond
    logging the new reason. It is also why a heartbeat that fails through its
    retries stops a stream today, including under the heartbeat kill
    switch's 503.
  - Owners retire through deploys without draining (§4.2), so this cuts
    streams only after a crash, a revocation or a forced exit. That is a cost
    today's design does not have: a Python instance's crash cuts no stream,
    since the state is in Spanner.
- **`retry`** is a 503. For a heartbeat, once its retries are spent, it stops
  the stream, which then settles. A terminal is answered `retry` only when the
  drain log refuses it or Spanner is unavailable. The enclave then retries the
  settle from its queue (`settlement_retry.go` at `a06050f`):
  - six attempts, with delays of 0, 0.5, 1, 2, 4 and 8 s between them,
    15.5 s in all;
  - each attempt has its own 28-second transport budget;
  - one queue worker serves every queued settle, so a job can also wait
    behind others.

  That queue is the whole budget, so a Spanner outage longer than it loses
  those settles (§4.8).
- **A stream's hold before its first heartbeat.** Today such a hold waits out
  the 2-hour reservation time (`GATEWAY_RESERVATION_TTL_SECONDS`). Here it
  would also hold the trust allowance, so a short blip could refuse a small
  workspace's grants for hours. Releasing it sooner needs the enclave:
  - Today the enclave sends the first heartbeat only when the provider's
    first byte arrives (`selectedRoute.Ready()` in `serveStreaming`). An
    allowance would then have to bound the provider's time to first byte:
    minutes for reasoning models, with a tail. That tail, and any provider
    incident beyond it, would release live streams whose first heartbeat is
    then refused after a long, already-paid wait.
  - So the release waits for a heartbeat at stream open, before the provider
    answers, a quill-cloud-proxy change (§9). An enclave that sends it
    declares that in its Stage D boot registration too, and the release
    applies only to holds admitted for such a boot. Then a streaming hold
    for which its owner has issued no heartbeat record by the first-heartbeat
    allowance plus the heartbeat grace is released uncharged by that owner. A
    draining lease's
    heartbeats are refused, and its holds end as §4.8 says, so the release
    does not apply there, and a hand-off record need not carry the boot's
    declaration.
    The allowance is the authorize-to-heartbeat latency, with the provider's
    latency out of it. The fast path admits only streams the enclave
    heartbeats (§4.11), so this never releases a stream that runs without
    heartbeats.
  - The test is that no heartbeat record was issued, not that none was
    acknowledged or stored. A publish the owner issued and never saw
    acknowledged can still be stored (above), and the owner cannot tell. A
    release issued beside it would put both in the log. `TerminalOrder`
    produces that sequence for either weaker test (§5.1). A hold with an
    issued heartbeat is instead reaped at its snapshot, as today, once the
    republished record is stored. With no heartbeat issued the enclave
    delivered nothing and sends no settle, so nothing can still be owed.
  - Until then every streaming hold keeps today's 2 hours. A burst of
    first-heartbeat failures holds those estimates against the trust
    allowance for up to 2 hours, so a small workspace can get 503s with
    `Retry-After` for that long. That is the cost of not cutting live
    streams.
- Non-streaming holds never heartbeat, and keep today's 2-hour reservation
  time.
- **A Spanner stall longer than the expiry window cuts streams fleet-wide.**
  Renewals fail, leases reach their cutoff, and heartbeats get `retry`. Today
  a stall longer than a heartbeat's 5-second budget already does this, since
  every heartbeat is a Spanner commit. The expiry window is sized as a
  multiple of Spanner's observed commit-stall tail (§9).

**Terminals.** A settle moves e out of `held` and a into `consumed`. A refund
moves e out of `held`.

**Heartbeats** are validated, and only accepted ones are published under the
lease. A heartbeat is answered after its publish is acknowledged.

- Today's validity rules carry over (`heartbeat_gateway_atomic`):
  - a lower sequence, or the same sequence with another hash, is stale;
  - the same sequence and hash is a replay, answered with the deadline
    already granted, without a second publish;
  - a changed endpoint, regressed usage, usage beyond the authorized tokens,
    or a running charge above the hold's cap is rejected.
- A signed deadline comes back with each answer. A heartbeat whose publish is
  acknowledged after the deadline it echoes is answered `deadline_passed`.
- The owner keeps each hold's latest valid snapshot in memory. The log keeps
  them all.

**Reaping is ordered in the log.** A reaped hold is charged its last valid
snapshot, as today's reaper does in production. (`scripts/deploy/rollout.sh`
sets `TR_REAP_SNAPSHOT_BOOKING_ENABLED=true`; the code default is false.)

- **In money, that is the last accepted heartbeat's running charge.** The
  owner prices each heartbeat once, through the same frozen fee layers as a
  settle: the receipt fee and the app markup on top of the usage
  (`delivered_usage_charge_microdollars` in `storage_gcp_stage_d.py`). Every
  accepted heartbeat record carries that running charge, as today's heartbeat
  answer does (`running_micro`).
- Every terminal record, reaps included, carries its money fields as a settle
  does. The auditor books a record's amount and never prices a record itself,
  so the owner's reap and the auditor's reap of one hold charge the same
  amount, and the checkpoint audit compares like with like.

- **While the lease is open,** the owner reaps a hold still open at its
  deadline plus a grace. It publishes a reap record naming that hold and its
  snapshot, before its cutoff. The record reaps only that hold. A hold for
  which it issued no heartbeat record has no snapshot: that hold, a
  non-streaming request's or a stream's whose first heartbeat never came, is
  released uncharged at its end of life plus the grace instead, after the
  same look at its drain-log rows as before a reap, so no hold outlives the
  life the authorization gave it while its lease is renewed.
- **Once the lease is draining,** the auditor publishes ticks, each carrying
  its time (§4.8). Once S is stored, a hold with no terminal is reaped when a
  tick comes whose time has reached its deadline, as of that point in the log,
  plus the grace. A terminal in the drain log by then wins.
  - The grace is longer than twice the skew allowance. So a heartbeat
    acknowledged before its deadline is received before any tick that could
    reap it, and a renewed stream is never reaped.

**Decision 70 stays.** When the snapshot wins, a later settle or refund
charges nothing more.

**Times** are today's, capped:

- the gateway ends a stream at 2 h 15 min;
- the reaper acts at a deadline capped at 2 h 20 min, plus its grace.

### 4.6 Keys

- **Capped keys stay synchronous at first,** like window-limited and
  `budget_strict` keys (§4.11). On the fast path, a lowered cap could be
  overspent by the leases already out.
  - One class no longer does, behind a switch: a capped key that is not
    `budget_strict`, while the room under its cap is at least ten of the
    request's holds, is answered by the edge with no key hold
    ([`fast-admission-e2-soft-caps.md`](fast-admission-e2-soft-caps.md)).
    That gives up the exact cap for that class. Each node counts what it
    answered on the key in the last five minutes on top of the ten holds, so
    one edge process's unsettled answers never exceed the room it read when
    it last answered, and a burst can pass the cap by at most the largest
    room a process reads while it lasts, once for each edge process (that
    note's §4.5). A request near the cap, and every strict key with a cap,
    stays synchronous.
- **Uncapped keys:**
  - The auditor books usage per key to `tr_key_limit`, with the lease's other
    bookings. It advances the key's window counters too, as `release_key`
    does.
  - Revocation reaches admission through the key-status cache, whose maximum
    age is short and stated as the exposure. A bulk deletion (#1496) is many
    revocations at once and reaches admission the same way.
  - Deleting a key removes its entities and keeps its `tr_key_limit` rows
    (`SpannerApiKeys.delete`), so the auditor can still book a deleted key's
    usage.
  - **A key with no row never fails the lease's commit,** which also carries
    the credit bookings, the winners and the progress. The auditor books a
    key's usage to its recorded shard, else to shard 0, creating that row if
    the key has none, and logs it. Today's settle raises in that case
    (`_release_key_or_skip_deleted`), which parks one settle in the outbox;
    the same raise in the auditor would stall a whole lease.
  - A cleanup of `tr_key_limit` rows waits until no open or draining lease
    could hold the key's requests, the same fence as adding a cap.
- **Adding a cap, a window limit or `budget_strict`** moves the key to the
  synchronous path.
  - The change bumps the workspace's key-status version.
  - A grant carries the version current when it was made. An owner admits
    under a lease only with a key-status cache at least that new.
  - Owners stop admitting the key once they see the change.
  - Python enables the cap when every lease that could hold one of the key's
    earlier holds meets one of two conditions:
    - it has a booked checkpoint record that applies the change and shows
      none of the key's holds open;
    - it has finished draining.
  - The key's booked usage then includes every fast hold. Until then, the key
    answers 503 with `Retry-After`.

### 4.7 Budget, pauses and debt

**The identity, per credit shard.**

- `reserved` equals:
  - the remaining allocation on that shard of every open or draining lease;
  - plus the unsettled synchronous holds on that shard.
- Every term is a Spanner value.
- Both the lease audit and the existing counter reconciler
  (`storage_gcp_counter_reconcile.py`, which counts request holds but not
  leases) check this one identity.

**Booking** uses matched shard allocation. A lease's booked consumption raises
`total_usage` and lowers `reserved` on the same donor shard, so that shard's
headroom is unchanged.

**A negative shard is covered at once, or marks every shard.**

- Consumption that finds its allocation too small, a fault (§4.2), is booked
  as usage on the lease's first donor shard.
- Any write that leaves a credit shard negative covers it in the same
  transaction, moving credit from the workspace's other shards' headroom.
- Only if the workspace's signed sum is negative does the write instead mark
  every shard row of the workspace in debt.
- Every writer that can leave a shard negative does this:
  - a settle or reap that overruns, and a shortfall reserved for a lease by
    its owner, a front door or the auditor (§4.2);
  - federated settlement, which books on shard 0
    (`storage_gcp_federated_settlement.py`);
  - debits and chargebacks.
- **How a settle covers its shard.** Its update of its own row returns the
  new headroom (`THEN RETURN`). Only if that is negative does the transaction
  then take donor rows, in ascending shard order.
  - Two settles going negative on different shards can wait on each other.
    Spanner's wound-wait aborts one, which retries.
  - Covering stays rare when a workspace's shard count follows its balance,
    as the credit-shard convoy incident recommended
    (`docs/incidents/2026-09-25-credit-rebalance-convoy.md`). A workspace
    whose overruns are routine has too many shards for its balance.
- A reservation or a grant refuses a marked row. `reserve_credit` gains one
  condition on the row it already updates, so the hot path still touches one
  shard.
- **Money coming in repays debt first.** One shared primitive does it for
  every way money comes in: a release on a marked row, and the writers that
  spread credit today through `distribute_credit_amount`:
  `_credit_workspace_balance_tx` (payments, grants, auto-refill),
  `_credit_across_shards` (credit-transfer returns), the earnings-to-credit
  transfer, and the shard-admin credits. Into a marked workspace, it repays the
  negative shards first, in ascending order, in the same transaction. When
  the signed sum is no longer negative, the mark is cleared on every row, and
  only then is the rest spread over the shards as today
  (`distribute_credit_amount`). A customer who pays is never left behind a
  mark.
- **Lock order.** New multi-row writers (covering, repayment, marking) take
  credit rows in ascending order after their own row, then key rows.
  - Existing single-row attempts keep their order, such as authorize's scan
    of shards in random order.
  - Where two transactions lock rows in opposite orders, Spanner's wound-wait
    aborts one, which retries.
  - The cold paths that take the largest donor first
    (`rebalance_credit_for_estimate`, `_debit_escrow`) change to ascending
    order.
- So no shard is negative unless every shard is marked, and Python's
  per-shard check means the same as the signed sum.
- Today an overrun stays on the hold's shard. On a workspace with more than
  one shard, that shard can go negative while another stays positive, and
  Python can then spend the positive shard though the workspace has nothing
  left. A workspace on one shard, as new ones are since #1529, cannot be in
  that state: its only row refuses the next reservation. A one-time pass
  covers or marks every workspace that already has a negative shard, a
  one-shard workspace's only row included (§8).

**Returns repay debt first.**

- Releasing a lease's remaining allocation goes through today's release
  primitive (`release_credit`).
- On a marked row, freed money repays the negative shards first. It then
  absorbs unrecovered payment claims, and the recovery pause is re-evaluated
  (`absorb_unrecovered_recovery_tx`).
- An overrun lowers the signed headroom that grants read.

**Pause, revoke, trust downgrade, debt, or a switch out of fast mode:**

- Spanner refuses new grants for the workspace. After a trust downgrade it does
  so where the new tier or its allowance no longer lets a grant through.
- Owners learn from the state cache or a pushed control message that a
  workspace was turned off, within the cache's maximum age. They then stop
  admitting and close its leases (§4.2). A pause, a revocation or a trust
  downgrade reaches an owner that way, once the enabler turns the workspace off
  for it (`fast-admission-widening.md`).
- The debt mark (above) has a way of its own: each owner asks Spanner
  for the marks of the workspaces whose leases it has open, beside its renewals
  and as often, every five seconds by default, and closes the leases of those
  that are marked. A question that fails, or that has no answer by the next one,
  closes nothing. While none is answered, a lease goes on to the end of its
  maximum life. The Go edge learns the mark from its state cache.
  - The mark is set on headroom, which leaves leased money out. So a
    workspace whose balance is mostly in leases can be marked by a small
    overrun while it is solvent. It heals: owners stop, the leases return
    what they hold, the returns clear the mark, and grants resume.
  - To keep that rare, a grant leaves a floor of headroom outside leases, a
    tuning value (§9).
- **Exposure** after any of these, until every owner has stopped: what the
  workspace's open leases still reserve can be spent, plus what the requests
  admitted meanwhile, and those already in flight, overrun their holds by
  (§4.13).
  - Not `remaining`: refunds free held capacity, which new admissions can use
    until the owner stops. So the holds admitted in that time can add up to
    more than the leases reserve, while the charges cannot, overruns aside.

**Home settlement.** Deferred usage from a peer plane is booked to Spanner
unconditionally, as today. When `available` falls below the outstanding
leases, no lease is granted or topped up, and the owners close their leases.

### 4.8 The auditor, draining and owners that stop

The **lease auditor** is a consumer group on each region's settle log.
Pub/Sub gives each lease's records to one member at a time, in log order.

**It is the only writer of lease consumption.** Python still books
synchronous holds, through `settle_atomic`.

- Per lease, every few seconds, one Spanner transaction stores what any
  member needs in order to carry on:
  - the consumption booked since the last commit (§4.7), with per-key usage,
    and the remaining allocation, raised first to what the applied records
    say the lease needed (§4.2);
  - each open hold the log has shown, with its estimate, its latest valid
    snapshot (sequence, hash, usage and running charge) and its deadline;
  - the winners decided since the last commit, keyed by authorization, each
    with its pending work: its request records (for a refund or a release,
    its disposition record) and amount-sensitive side effects (§4.9);
  - its progress: the highest owner sequence number applied, and the last
    tick applied;
  - a commit version, which every commit advances.
- The transaction is conditional on the commit version it read, and it
  stores the winners in the same transaction as their bookings. It changes
  the lease's allocation and booked consumption by arithmetic on the row as
  it reads it there, since an owner or a front door may have raised the
  allocation since the member loaded the lease (§4.2). The commit
  version is the guard: a member that stalled cannot commit over another's
  work, since its commit fails and it re-reads. Within that, a member
  recognizes a duplicate terminal from the winners it has loaded.
- Only then does it acknowledge the records.
- **One guard on every write.** Everything a member writes for a lease is
  conditional on the commit version it read: its commit, a reap row, the
  close, the stop a gap makes, and an audit's alert and revocation, which
  it raises with the commit that stores the checkpoint. Pub/Sub can give a
  lease back to a member that lost it after another member committed, and
  nothing it redelivers brings that member's memory up to date. A write
  from that memory acts on what the member no longer knows: it reaps at an
  older snapshot than the one stored, stops the lease for a gap the log
  does not have, or alerts on a checkpoint above S that it never learned to
  ignore.
  - When the version refuses any of these writes, the member re-reads. It
    drops everything it applied and has not committed, with its place in
    the lease's records and in the drain log, loads the lease as a member
    taking over does, and applies again from there: the records Pub/Sub
    redelivers, and a draining lease's drain log from its start. Keeping its
    place would skip what it had applied and lost, and its close would then
    leave that unbooked.
- **Taking over a lease.** A member loads the progress and the open holds
  first, extending the records' acknowledgement deadlines while it loads.
  - It skips a redelivered owner record at or below the stored sequence
    number.
  - It recognizes another publisher's record by what it is for: a terminal by
    its authorization (a terminal for an authorization with a winner charges
    nothing), a tick by its number.
  - While a lease is open, only its owner publishes terminals, and never two
    for one authorization. So the stored winners are needed only once the
    lease is draining, and are loaded then.
- Each auditor node's ticker publishes ticks for the draining leases of its
  region, whichever member holds them, numbered by its clock's microseconds. A
  tick at or below the last that a member applied does not change the lease's
  progress. It can still set off what the drain has left to do.
- A gap in an owner's sequence numbers stops the lease's processing and
  alerts. Numbers are given at decision (§4.2), so this is the backstop for
  the lease's order: a later record stored without an earlier one shows as
  a gap, and is not booked.
  - Declaring a gap is one of the writes the commit version guards (above):
    a member another member overtook would compare a record with progress
    the stored row has passed.
  - A member commits what it applied before it declares a gap. The gap
    stops every later commit, so a fault it found in a checkpoint before
    the gap would otherwise never be raised.
- One transaction can carry many leases, each its own conditional statement.
  A statement that matches no row is that lease's failed commit, whatever the
  others did: the member re-reads that lease and acknowledges none of its
  records.
- Winners are stored packed, one row per lease per commit that has any,
  interleaved in the lease's row and deleted only with it. A row-deletion policy removes
  the row, and its packs with it, 7 days after the lease has closed with no
  pack's work pending. Spanner's policies delete on a timestamp column, so
  the row's is set when both have happened, and a lease with a pack whose
  work never completes keeps it unset and stays.
  - No pack goes before its lease's row. So while the row is kept, every
    winner the lease stored is, and a lease the auditor closed with no
    winner for `A` stored none: the `released` answer (§4.5) rests on that.
    A pack that went alone would turn a charged winner whose record awaits
    rebuilding into a false `released`.
  - That pending work leaves every winner a written record: a charged winner
    its generation record, a refund or a release a compact
    disposition record with its boot binding (§4.9).
  - The 7 days outlast the enclave's queue, which holds a settle for at most
    about 52 hours: 1,024 jobs on one worker, each with at most six attempts
    of up to 28 seconds (§4.5).
- The auditors divide the pending work by lease, in the order in which the ring
  scores them for the lease's ID. Each still reads the list of all packs whose
  work is not done, and remembers when it first saw each. The first auditor of
  a lease works its packs at once. The next takes over once a pack has waited
  two minutes, the one after that at four. So a node that is alive and stuck
  holds its leases' work up for two minutes, and one that is gone only until
  the others' view of the members says so. An auditor whose own view is over a
  minute old, or over three readings when that is longer, works every lease, as
  does a process that only audits. Two that work one lease at once do no harm,
  as before. Without this division each node did the whole fleet's pending work.
  Ticks, marks of expired leases and the retirement of closed ones are not
  divided: they go by lease, not by request, and each is cheap.
- How many leases' pending work an auditor does at once (`-pending-workers`, 2)
  and how many messages each of its subscriptions has out
  (`-max-outstanding`, 1,000) are flags of the node.

**It audits the owners.**

- At each checkpoint record, the owner's cumulative `consumed` must equal the
  sum of the terminals it published with lower sequence numbers. A
  republished duplicate counts once. Adopted terminals are owner records, so
  they are audited the same way; their drain-log copies are recognized by
  record ID when the drain log is applied.
- A difference is a fault. The auditor alerts and revokes the lease, with
  the commit that stores the checkpoint (one guard on every write, above).
- The audit proves the owner's accounting consistent, not its prices right: an
  owner that priced every record wrongly, but consistently, would pass it.
  A heartbeat's running charge, and so a reap's, is capped at its hold's
  ceiling, the hold itself but for a stream's (§4.2); a settle can overrun
  its hold and is booked in full, as today (§4.2). Two
  checks cover pricing: the
  shadow comparator compares every per-authorization charge with Python's
  before cutover (§8), and afterwards a sampled job reprices records from
  their archived inputs (usage, frozen prices and fee terms) and alerts on any
  difference.

**Expiry.**

- A lease not renewed by its expiry plus the skew allowance is marked
  draining by the auditor.
- That transaction is conditional on the lease still being open, with the
  renewal the auditor read.
- By then the owner's cutoff has passed, so the owner neither admits nor
  decides under the lease.

**Draining.** A draining lease keeps its remaining allocation reserved until
every hold it could have admitted has ended, at a terminal or a reap:

- **If the auditor has applied the owner's final checkpoint record, or a
  hand-off manifest and every chunk it names,** the holds they list are all
  there are. A partial hand-off counts as none.
- **Otherwise,** the auditor knows the holds the log shows through heartbeats.
  Holds it cannot see end by the lease's expiry plus the 2 h 20 min maximum
  life, plus the grace.

Records that arrive meanwhile are booked against that reservation, terminals
by the first-terminal rule.

- A draining lease's heartbeats are refused (§4.5), so nothing extends a
  deadline the auditor has stored.

**The drain log and reaping.**

- The auditor publishes ticks under the lease, each carrying its time.
- While a lease is open, the auditor leaves its drain log to the owner.
- It reads a draining lease's drain log only after applying a tick it
  published once its own clock passed F plus the skew allowance, and after
  storing S. Owner records up to S come first.
- When a lease drains, its **fence time** F is stored with it: the expiry
  plus the skew allowance plus the owner's publish deadline. Every draining
  transaction stores it, the auditor's and the owner's alike (a final
  checkpoint or a forced exit), from the lease's last renewed expiry. So no
  draining lease lacks F. F has one use: the auditor publishes a fence
  tick only once its clock reaches F plus the skew allowance.
- **The owner boundary S.** When the auditor applies its fence tick, it first
  stores S, the highest owner sequence number it has applied, in the lease
  row, with T, the publish time Pub/Sub gave the tick as delivered. It does
  that before it appends any reap or decides any drain-log terminal.
  - A member, or a refill (Retention, below), stores S with T in the
    per-lease commit that advances progress to S, carrying the bookings and
    winners of every record up to S. So whenever S is set, every owner
    record up to it is booked, and one that arrives later is a duplicate of
    a record applied. Owner records that come after the tick S was stored by
    are therefore either above S, and ignored, or already booked.
  - S is written once, conditional on being unset. A member that takes over
    finds it set and uses the stored value. Its own commit of
    anything above S fails the commit-version guard, and it re-reads.
- An owner record above S is ignored, whenever it arrives. A late terminal loses, and a late
  heartbeat or checkpoint changes nothing; a remainder a late checkpoint
  returned is released at close anyway.
- S follows the order Pub/Sub received the records in. Their publish times do
  not, since servers' clocks differ, so a stored boundary is the only rule
  that every member can share. Owner sequence numbers are issued
  in order, and a republish reuses its number, so a record that Pub/Sub delivers
  after the tick is above S or a copy of one already booked. A refill reads an
  archive that has no order, and may put S higher than the first fence tick
  would have (Retention, below).
- It reads drain-log rows up to its read timestamp, in commit-timestamp
  order. A row committed later has a later timestamp, so none is missed.
- At a tick past a hold's deadline plus the grace, it reaps the hold by
  inserting a reap row, in a read-write transaction that first reads the
  hold's drain-log rows. A concurrent append for the same hold conflicts with
  that read, and one of the two retries. A terminal already there wins.
  - The reap is one of the writes the commit version guards (above): a
    member the lease came back to after another member committed and
    acknowledged a newer heartbeat would otherwise reap at the older
    snapshot.
- It books a draining lease's winners in that order: owner records, then the
  drain log.

**Close.**

- The auditor closes a draining lease only after applying a tick that it
  published once the drain's end condition held. Every owner record up to S has
  then been applied, and the drain log as far as the auditor has read it,
  including terminals for holds the auditor never saw. A record that was lost
  has not (Retention, below).
- The close transaction also reads the lease's drain log beyond what the
  auditor has applied. If it finds a row, it aborts, and the auditor applies
  the row first. An append checks, in its own transaction, that the lease is
  not closed. The two conflict, so an acknowledged append is never left
  behind by a close.
- It books what remains, releases the remaining allocation through the
  release primitive (§4.7), and marks the lease closed.
- A record for a closed lease charges nothing, as a settle after today's
  reaper does.

A new owner never reuses a dead owner's lease. It is granted a new one.

**Retention.**

- A lease with a record that waits undelivered does not close, and what is
  reserved for its open holds stays so, for as long as Pub/Sub keeps the
  record: 31 days. That covers a region whose Pub/Sub is down and a stopped
  auditor.
- The archive subscription copies the records to Cloud Storage on its own, so a
  stopped auditor does not keep them from being there.
- A lease whose owner sequence numbers show a gap does not close by the
  ordinary path. It stays reserved, and an operator refills it from the
  archive with `fastpathctl refill` (W2b).
  - **A refill is a member that reads the archive.** It loads the lease as a
    member does. It applies the owner's records from the archive, from the
    number after `applied_seq` on, and then one of the auditor's own ticks from
    the archive, all by the member's own rules. It commits them as a member
    does, conditional on the version it read. It has no rules of its own for
    who wins, what is charged or where S is.
  - **S is stored as the gap is cleared.** While `gap_seq` is set, no other
    member's commit, reap or close is taken. A refill's commits name the
    `gap_seq` they read, and are taken only while it stands on a draining lease
    without S. The last one stores S and T by the tick, as any member would,
    and clears the gap in the same transaction. So no tick finds the lease
    with some of the records applied and no gap, and a record that is stored
    later is above S, and ignored, or already booked. Later ticks drive the
    drain log, the reaps and the close by the ordinary path, once the members
    that saw the gap have forgotten the lease.
    - Nothing was decided by another boundary before: a gap is stored only
      while S is not, and without S no reap is appended and no drain-log
      terminal is decided. So a refill may take a record that was stored after
      an earlier tick, and S is then higher than that tick would have put it.
    - A refill that ends part way leaves the gap set. Run again, it goes on
      from the stored `applied_seq`. Of two at once, the version lets one
      commit, and the other reads the lease again.
  - **Completeness first.** A refill writes nothing until all of these hold.
    Otherwise it says which one does not, and the lease stays reserved.
    - The lease is draining. The ticker drains a stopped lease as it does any
      other, once its expiry and the skew allowance have passed. If its owner
      is still renewing it, the operator revokes the renewal first and waits.
    - Nothing of the lease can have expired unread. The lease row says when it
      was granted (`granted_at`, Spanner's time, which W2b adds), and the
      sample below was taken less than 31 days after that, by a margin. A lease
      that is older, or that was granted before the column was there, is
      refused.
    - The archive has a tick of the lease that carries a time of F plus the
      skew allowance or later. The archive holds every message published up to
      a margin after T, the publish time that Pub/Sub gave that tick: in a
      sample taken later, the archive subscription's oldest unacknowledged
      message was published after that, or there is none. The subscription
      acknowledges a message only after the object holding it is finalized. A
      sample that is missing is no answer.
    - Every number from `applied_seq` + 1 to the highest that the archive has
      for the lease is there, and that is at least `gap_seq`. Copies of one
      number have the same bytes. A number that is missing may still come, as a
      publish that timed out can be stored later. If a later run finds it
      missing too, a person decides.
    - Every record under the lease's ordering key can be decoded. One that
      cannot be may have the highest number, so the refill stops at it.
  - **What a refill takes on trust.** It cannot see for itself that the archive
    was left alone. A subscription that was made anew, sought, or wrote to
    another bucket for a time looks like one that delivered everything here,
    and an object that was deleted leaves no trace among the others. So a refill
    first reads all that it needs, and before its first commit it asks the
    operator to answer for two things. From the lease's grant to the sample,
    nobody changed the settle log's topic or its archive subscription. From the
    grant to the end of the reading, nobody deleted or replaced an object of the
    archive. Nothing in the system does any of these by itself. An operator who
    cannot establish it for all of that time, from the audit logs or otherwise,
    says no, and the lease stays reserved.
  - **What is read.** The archive's files are Avro with message metadata, named
    by the time they were begun. A message is in a file that was begun at most
    a file's longest duration before it was published, or at any time after,
    and the files keep no order between messages. So a refill reads every file
    whose name's time is from `granted_at`, less that duration and a margin, to
    the sample, plus a margin, and stops at nothing sooner: the highest number
    is known only when all of them are read. The margins here and above cover the
    clocks of Pub/Sub's servers, and the whole seconds that the metric counts
    in.
  - A refill reads the archive's bucket and the subscription's metric. The
    nodes' account can read neither, and gets no such right: an operator runs
    it.
- **The settle log's subscriptions keep a message 31 days,** the auditor's and
  the archive's, as the record topic's do: Pub/Sub's most. (`infra/fastpath.tf`
  had seven days until v45.)
- **Two kinds of record are lost to the auditor:** one that waited longer
  than 31 days, and one that it cannot decode, which it passes over with an
  alert. If an owner's record with a higher number, that can be decoded, is
  delivered before the fence tick, there is a gap, and the lease stops. If none
  is, the lease looks like one whose owner wrote nothing more: S is stored
  below the lost record, and the lease can close without its charge, though the
  owner may have answered it as settled.
  - The first kind has no alert of its own. The lag alerts are meant to come
    long before. When a record may have expired unread, an operator looks at the
    region's open and draining leases before an auditor runs there again.

    So that this need not be remembered, a lease without a stored S is stopped
    once it was granted 25 days ago or more by Spanner's clock, or when it has
    no `granted_at`: before a record of it can expire unread, at 31 days. An
    ordinary commit of it is refused. The auditor then stores a gap at the
    number after the last one applied, raises the gap alert, and only after that
    acknowledges its deliveries. The gap says nothing of what the auditors held,
    and need not: a refill goes by the archive, once that has all that was
    published before the fence tick. `Renew` refuses it too, and its owner drops it. A lease
    with S stored goes on as before. So does a refill's commit. The six days
    are there only when the stop is found soon after day 25, since a lease that
    nobody looked at until day 31 has lost its records in the subscription, and
    the archive, which keeps them 35 days, is then the only source. A lease
    that is served lives hours, so this meets only one that no auditor finished
    for weeks.
  - The second kind is why a new field takes two releases
    (`docs/runbooks/fastpath-deploy.md`).

**When an owner's region is lost.**

- **If Pub/Sub in that region still works,** an auditor run from another
  region drains the region's leases from the log.
- **If Pub/Sub in that region is down,** records acknowledged there cannot be
  read until it recovers. Its leases stay reserved, and draining waits.
  Nothing is released from them meanwhile. The region's owners cannot publish,
  so they stop admitting.

**What can be lost,** beside a record in the log that the auditor never reads
(Retention, above): a request whose gateway could not get a settle or
heartbeat into the log within its retry budget. That is what happens today
when Python is unreachable: the first durable point is Python's
`tr_settle_outbox`, written when the settle reaches Python.

- Such a request is charged as a reap, at its last snapshot, or not at all.
- That includes a settle refused while Spanner is unavailable for longer than
  the enclave's retry queue lasts (§4.5). The queue holds 1,024 settles per
  enclave and drops the oldest when full (`settlement_retry.go` at
  `a06050f`), so an outage that fills it loses settles before their attempts
  run out.
- A durable settle outbox in the enclave would close this. It is a
  quill-cloud-proxy change (§9).

### 4.9 Settle durability, records and side effects

- **Records before acknowledgement.** Settle, refund, heartbeat and reap
  records go to the lease's log before they are acknowledged, and a draining
  lease's terminals to its drain log.
  - If the publish fails, the answer is an error, and the gateway retries as
    today.
  - Nothing is booked against a lease without its record. An owner's raise
    can land before its record does (§4.2): it reserves, books nothing, and
    is released at close.
- **Request records.** Whoever records a settle, the owner or a front door,
  first publishes the full request record to the unordered record topic,
  keyed by authorization, and waits for its acknowledgement. Only then does it
  record the settle, on the lease's log or in its drain log, with the full
  record's digest.
  - A stream's first heartbeat also publishes its full authorization record
    (model, endpoint and frozen prices). The two publishes go out together,
    and the heartbeat is answered after both are acknowledged, so the first
    byte waits for one round trip, not two.
  - The first heartbeat record itself carries what a reap's request record
    needs: the model, endpoint, frozen prices, fee and markup terms,
    workspace and key. Later heartbeats carry only their snapshot and running
    charge. So a reap never depends on the authorization record having
    arrived, which only adds detail.
  - The record topic's subscription is acknowledged only after staging, so a
    ClickHouse outage shorter than the subscription's 31-day retention loses
    nothing. The record topic's Cloud Storage export is the backstop: a
    staged record lost in ClickHouse is rebuilt from it. While a winner's
    records wait, disposition lookups answer from the stored winner.
  - A consumer stages the full records in ClickHouse, keyed by
    authorization.
  - The auditor writes each authorization's generation record
    from its stored winner and the staged record with the winner's
    authorization and digest, after the commit that stored the winner. An
    authorization can have two staged records, an original and an enclave
    retry's compacted copy, so the join is never by authorization alone.
  - A reap has no full record from a gateway. The auditor builds one, from the
    first heartbeat record (model, endpoint, frozen prices, fee and markup
    terms, workspace and key) and the reaped snapshot's usage and running
    charge, names the heartbeat record it came from (its owner sequence), and
    publishes it to the record topic before the reap's outcome, which names
    its digest. So a reap is rebuilt from the record topic's export alone,
    like a settle.
  - It first publishes the winner's outcome to the record topic: the
    authorization, the outcome, the cost, the boot binding, and the digest of
    the winning terminal's full record. The digest picks the winner among the
    archived full records: an enclave's retry can carry a compacted record
    with a different digest than the original, since its queue keeps only the
    billing identity and measured usage (`compactSettlementRetryJob` in
    `settlement_retry.go` at `a06050f`), and both are archived. So once the
    pack is deleted, every written record can still be rebuilt from the
    topic's Cloud Storage export, as staged records are. A winner's pending
    work is done only once that publish is acknowledged and its records are
    written.
  - The two message kinds on the record topic, full records and outcomes,
    carry a `kind` attribute, which the staging consumer and the export
    reader both read. An outcome republished after a crash is identical to
    the first, so the export may hold duplicates, and readers keep one.
  - A lookup that finds no winner and no record for an authorization whose
    lease the auditor closed reports it, and a periodic check compares
    outcomes with records. Either one rebuilds the missing record from the
    export. Until then lookups answer `pending`.
  - A staged record is removed only once its winner's records are written,
    or once its lease has closed with no winner that needs it, as for losing
    and refunded terminals. A staged record never expires while the auditor
    is behind.
  - The pending work is stored with the winner, so a crash between the two
    leaves it to be done (§4.8). Writes are idempotent on `A`.
  - Amount-sensitive consumers act once per winner: budget alerts,
    auto-refill, metadata webhooks, routing feedback and route-fallback
    reports.
- **Lookups.** Disposition and evidence lookups answer from the stored winner
  while it is kept, then from the records, with ClickHouse within the records
  bound for `gateway_request_id`, and `pending` when neither has one, as
  today's helper does. That covers winners from the drain log and from
  closed leases: the enclave looks a disposition up after a settle times
  out, and counts a loss when it reads `reaped_snapshot` (`main.go` at
  `a06050f`).
  - The owner mints A with its lease in it, so a lookup by A alone reads that
    lease's packs, bounded by the commits in the lease's maximum life, and
    the records, which are keyed by authorization. A is `gwa-`, the lease
    ID and a random suffix, at most 64 bytes, which `tr_reservation`'s and
    `tr_gateway_authorization`'s authorization columns and the ClickHouse keys
    hold; the lease ID's length sets the suffix's. Today A is `gwa-` and a
    UUID (`_new_gateway_authorization_id`), and no consumer parses it.
  - A refund or a release writes no generation record, as today, so the
    auditor writes it a compact disposition record instead: the
    authorization, its outcome and its boot binding, which a boot-signed
    lookup checks. An owner's refund or release record carries the binding;
    a refund the drain log decides has no full record, so its winner takes
    the hold's, which the hold's row keeps from the first heartbeat record
    or the hand-off (§4.8), else the one its money fields state (`"boot"`,
    as every refund states it). A winner with neither is recorded without
    one, `boot` left out and the column NULL, which no boot matches. A
    release's outcome is `released` in its
    winner, its record and every answer. Today's values are `settled`,
    `reaped_snapshot` and `refunded`. The enclave counts a loss from
    `already_settled` without `settled`, and from a lookup only for
    `reaped_snapshot`, so a new value is safe. So after the packs are
    deleted, every winner still has a record, and only an authorization the
    auditor never saw answers `pending`.
- **What stays synchronous for now.**
  - Synthetic-probe workspaces, so release gates keep reading Spanner.
  - OAuth-app keys with a markup, until payouts have a durable obligation tied
    to each charge.

### 4.10 Routing

- Python compiles routing into a versioned, signed snapshot on every catalog or
  health change.
- A snapshot that fails verification keeps the previous one, and one past its
  freshness limit stops fast admission.
- Per-workspace inputs are cached under the maximum age.

### 4.11 What stays synchronous at first

Credit-funded keys on standard catalog routes go first: requests that do not
stream, and streams the enclave heartbeats. "Standard" is Python's own
predicate, `standard_endpoint_pricing` in authorize: no custom or
user-provided model, no partner billing, no additional-cost reservation and
no native batch. A pricing kind added later is outside the fast path until
it is put in. These stay on today's Python path:

- streams the enclave does not heartbeat. The owner decides that with
  today's rule (`_stage_d_eligibility_reason` in `gateway.py`) and its
  inputs:
  - the same kill switches and pilot set (`stage_d_eligibility_enabled`,
    `stage_d_heartbeat_enabled`, `stage_d_pilot_workspaces`);
  - the request's verified Stage D boot signature, from a boot whose
    registration declared that it heartbeats. A verified boot alone does not
    prove it: at `a06050f` a boot in the spend-lease shadow mode registers
    without heartbeats on (`initializeSpendLeaseShadow`), and the Stage D
    signer falls back to that key (`stageDBootDigestSigner` in
    `spend_lease.go`).
    - The enclave sends the declaration when it registers (§9), computed from
      `stageDConfig.usageHeartbeat` on the one registration path its boot
      runs, so a boot declares nothing it does not do. At `a06050f` there are
      two paths, Stage D and spend-lease shadow (`main.go` skips the Stage D
      path when a spend-lease flag is set). At `29be0fdd` there is a third:
      in speculation shadow mode (§4.13) a boot registers through the Stage D
      path even with heartbeats off. Its periodic re-registration runs from
      that same path, so a boot's declaration changes only with a new boot.
      Python stores it on the boot record, `GatewayBoot`, from the
      registration route (§8). There are two declarations, heartbeats and the
      heartbeat at stream open, and a missing one means undeclared.
    - A re-registration replaces the declarations with what it sends. Today's
      `observe_gateway_boot` keeps fields the new registration omits, so it is
      not reused for them.
    - Until registrations carry it, every stream stays on Python. Python's own
      rule reads the same field behind a setting, turned on only when every
      digest in the accepted image list belongs to a build that declares. That
      closes the same gap on today's path; reading it sooner would end today's
      Stage D for every enclave;
  - streaming `chat.completions` or `responses`, priced in credits on
    standard endpoints, outside the priority and auto service tiers. The
    enclave applies the same route test (`stageDStreamEligible` in
    `stage_d.go`).

  A stream the rule refuses goes to Python, so a streaming `/v1/messages`
  request stays: `serveMessages` relays it without heartbeats. Releasing a
  hold before its first heartbeat (§4.5) assumes the stream heartbeats.
  The owner applies the switches as Python does: with heartbeats disabled it
  answers heartbeats `retry`, which ends running streams as today's 503 does
  (§4.5); with eligibility disabled it admits no new streams on the fast
  path and keeps serving those it admitted;
- requests that name the priority or auto service tier, whether or not
  they stream. Python holds them at the priority price and bills the tier
  the provider reports at settle (`_actual_service_tier_or_error`), and the
  envelope carries one price table;
- requests that carry a speculation descriptor, which Python alone answers
  (§4.13);
- requests with an `Idempotency-Key` (§4.3);
- BYOK routes, custom and user-provided models, partner-billed routes
  (Parasail Liberty's fixed tariff and minimum), Polyphemus selection,
  native batch, video and image jobs, and hosted tools with
  `additional_cost_reservation_microdollars`;
- x402 and federated (deferred-settlement) keys;
- keys with lifetime caps or window limits, and `budget_strict` keys (§4.6).
  A `budget_strict` key with no limit, which can never gain one, is the
  exception the edge decides behind a switch, with no key hold
  ([`fast-admission-e2-strict-keys.md`](fast-admission-e2-strict-keys.md)).
  A capped key that is not strict, while it is far from its cap, is another,
  behind its own switch, with a stated overshoot
  ([`fast-admission-e2-soft-caps.md`](fast-admission-e2-soft-caps.md));
- OAuth-app keys with a markup, and synthetic-probe workspaces;
- workspaces that are paused, in debt, below the minimum balance, or below the
  trust tier that allows leases. That tier is 3 at first (`trust_tiers.py`).
  A workspace earns it with an approved owner identity, a first payment at
  least 30 days old, at least $50 paid, and no refund or dispute. Tier 1 is
  one succeeded payment, which a stolen card that cleared also has, so it
  gets no allowance.
  - The grant reads the effective tier, as stored on the credit rows it
    already reads. An operator's override to tier 3 counts: that is what an
    override is for, and it is how a workspace funded by a grant of credit
    gets leases. Evidence of fraud (a chargeback, or a refund given as
    fraudulent) latches the tier to zero at once
    (`trust_latched_at`), while the stored number changes only at the tier
    job's next pass, so the grant and the state cache read the latch and
    the pause too.
  - The grant does not refuse on the age of the trust reconciliation, as
    the speculation issuer does. That watermark is the provider's, shared by
    every workspace: its ordinary age reaches 45 minutes of the issuer's
    hour, and one customer's webhook retried for half an hour would stop
    every grant in the fleet. What leases do about a stale reconciliation is
    open (§9).
  - Nothing acts on the tier today but the speculation shadow, which
    dispatches nothing. Enforcing it in the grant is a condition of the
    pilot (§8). Lowering the tier is Joseph's call (§9).

Token volume is concentrated. As of 2026-07-19, one workspace accounted for 74%
of all tokens to date, so a narrow fast path still carries most of the traffic.

### 4.12 The gateway load balancer and receipt keys

Each region's gateway group goes behind a regional external passthrough Network
Load Balancer:

- TLS still terminates inside the enclave, so attestation is unchanged.
- **Scale-in needs an application-aware retirement.**
  - An instance chosen for removal fails the load balancer's health check, so
    it gets no new connections.
  - It also closes the connections it already has, since keep-alive
    connections outlive the health check: `Connection: close` or GOAWAY when
    a connection is idle, and 503 only for a request that arrives after that.
  - It keeps its in-flight requests and their settlements running, and exits
    only after they end, up to 2 h 15 min. Today's enclave shutdown cancels
    requests after 90 seconds, so this is a quill-cloud-proxy change (§9).
  - The load balancer's own connection draining stops at one hour, so it is
    not relied on.
  - GCE's autoscaler does not wait that long, so a small controller retires
    instances this way, or the autoscaler stays scale-out only
    (quill-cloud-proxy #432).
- Receipt keys move off DNS discovery, which has an instance-termination gap.
  Boot-registry registration, with attestation history, becomes the publication
  path, required before an instance takes traffic.

### 4.13 Work in flight on the same path

Checked on 2026-10-05 against quill-router `b9935f92` and quill-cloud-proxy
`c21dc893`. The enclave facts this design cites at `a06050f` and `29be0fdd`
still hold there (`stageDStreamEligible`, `serveMessages` without heartbeats,
the settle queue and the heartbeat attempts), except the registration paths,
which §4.11 now lists.

- **Speculative invocation** (`docs/speculation-protocol-v1.md`). The enclave
  starts the provider request before authorize answers, under a signed grant
  that lasts at most 30 seconds and carries a bounded number of permits;
  output waits for the ordinary authorize. It is in shadow only: the router's
  observer (#1457) and the enclave's coordinator (quill-cloud-proxy #439) are
  both merged with their modes off, and shadow starts no provider request.
  Once it dispatches, it will hide authorize's latency; it leaves authorize's
  Spanner commits either way. Fast admission removes both. So:
  - **A workspace takes one or the other.** A workspace on the fast path
    gets no speculation grants, for any of its requests, including those
    that stay synchronous (§4.11). Its lease holds and speculation grants
    then have one bound, the lease allowance, not two to be added up. (A
    grant's own bound is `min(tier ceiling / 100, paid headroom / 10, $1)`,
    and the protocol leaves "all other issued rights" to its caller.)
  - For the issuer, a workspace is on the fast path when fast mode is on for
    it or any of its leases is open or draining. The issuer reads that in the
    strong snapshot it already takes, a standalone Python change (§8).
  - **The switch is serialized with both issuers and counts what is
    outstanding.** Stopping new grants cancels nothing already issued, and
    the protocol keeps a grant's exposure across its expiry and cancellation.
    - Turning fast mode on closes the workspace to new grants, in the
      issuer's own row and transaction. The first lease is granted only
      after every issued grant's start deadline has passed. What the issuer
      records as the workspace's exposure is subtracted from the lease
      allowance. Today that figure only grows (`exposure.micro` in
      `services/speculation_shadow.py`), as the protocol requires, so the
      subtraction is permanent, at most one dollar, until speculation's real
      permits name what lowers it.
    - A request that carries a speculation descriptor is always answered by
      Python, which alone issues the acceptance marker. So an execution
      already started under a grant completes on the synchronous path.
    - Turning it off stops lease admission and drains the leases (§4.7).
      Grants resume only once every lease of the workspace has closed, which
      the issuer reads in its snapshot.
    - So the workspace's lease holds and speculation grants in flight never
      exceed its trust allowance, in either direction. Its synchronous holds
      are outside both, bounded by headroom as today.
    - This rule binds speculation's real permits, which are not built; today's
      shadow can dispatch nothing.
  - Speculation keeps its value for workspaces that are not on the fast
    path, and until fast admission ships.
  - A grant's paid headroom never counts leased money: leases sit in
    `reserved`, and the issuer reads `total_credits`, `total_usage` and
    `reserved` (`storage_gcp_speculation_shadow.resolve`).
  - Both rest on Stage D heartbeats: a grant's route must be Stage D, and the
    fast path admits only heartbeated streams.
  - The enclave decodes authorize and settle answers, errors included, and
    the compiled service must serve the same bytes. Only the error envelopes
    and the speculation wire are frozen (`tests/fixtures/speculation_v1/`,
    #1429 and #1485). The success answers the enclave decodes (authorize's
    `stage_d` payload; settle's `already_settled`, `settled` and
    `disposition`) have no fixture, so in shadow Python's answer to the same
    request is the reference (§8).
- **The Python path's own diet.** Authorize folded its pause read into the
  credit reserve (5 round trips, `c74e79b9`), settle became one commit
  (#1465), and its counter releases joined that commit's batch (#1456, 6
  operations). On 2026-10-03 the path cost about 2.3 commits per generation,
  down from 4.3 two days earlier. This is the path the synchronous cohort
  keeps (§4.11) and the reference the shadow comparator checks against, so
  its statements are the ones the compiled service must match.
  - On 2026-10-04 authorize's first credit reserve joined its key and insert
    batch (#1516). When the first credit shard it tries has room, that is
    three operations in the transaction, with the credit shard's lock held
    across the commit alone. A miss rolls the batch back and reruns the
    sequential path, at more operations than before; production's statistics
    put first-shard misses near zero (#1526). A re-observed receipt key no
    longer commits an empty transaction (#1524), which was about 850 commits
    an hour.
  - What #1516 measured is the cost this design removes. On 2026-10-03, at
    about 40,000 authorizes and settles an hour each, 4.5 to 6.1% of
    authorizes and 3.1 to 4.5% of settles aborted, and 68 to 80% of the lock
    wait was on one workspace's credit shards. That contention is per
    request. A lease takes a workspace's requests off those rows.
  - A design that folds settle's authorization read into the first statement
    of its money transaction is written and parked (`settle-one-read.md`,
    #1530). As it counts them, an ordinary settle goes from four client
    operations to three; the six above include two reads it leaves out.
    That is one round trip to `nam6` less, an estimated 9 to 16% of settle's
    p50, depending on the region. Its acceptance test is answers and stored
    records identical, byte for byte, to today's. So the synchronous cohort
    and the comparator's reference are the same with it or without. On the
    fast path a settle its owner takes waits for no Spanner write: it waits
    for two publishes in its own region, its full record's and then its own
    (§4.9, §4.5). One that goes to the drain log still waits for a Spanner
    append.
- **Async settle on the settle outbox**
  (`docs/design/async-settle-outbox-v1.md`, #1545). Joseph approved its
  direction on 2026-10-06, and the design merged that day. Nothing of it is
  built; it is to ship behind a flag and a client's opt-in. For a narrow
  cohort, Python's settle answers `pending`, with the exact charge, once one
  commit has stored a durable intent and checked that the reservation is
  still open. The outbox drain books the intent later, through today's
  finalize. Authorize's answer gains a frozen billing snapshot (#1390,
  below), its hash, a signed settlement ticket and `async_eligible`.
  - **It takes no request the fast path takes.** Its cohort leaves out
    requests under leases, as #1390's eligibility does. Admission enforces
    it per workspace: a fast-path pilot workspace is outside async
    admission even when admission covers every workspace, unless the
    operator lists it in `TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES`
    (`fast-admission-e2-g15-async.md` §4.5). Once the pilot covers every
    workspace the rule is held per request: a leased authorization takes
    no ticket, and its workspace's other requests may
    (`fast-admission-widening.md` §9.1). It changes the
    synchronous path, which this design keeps for the synchronous cohort
    (§4.11) and as the comparator's reference (§8).
  - **It moves latency, not load.** A settle's answer stops waiting for the
    booking: #1545's sketch measured the synchronous settle's p50 at 103 to
    703 ms, by region. But a drained settle commits five times: its intent,
    then, on today's drain, the claim of it, the booking, the benchmark row
    and the mark, one transaction each (`drain_settle_outbox`). The benchmark
    row has an outbox of its own, which production runs
    (`TR_ANALYTICS_OUTBOX_ENABLED`); the one-commit settle above puts it in
    its booking's transaction, and commits once. So for the requests async
    takes, the path's 2.3 commits per generation rise by about four.
  - **An overrun reaches Spanner when the drain books it.** The intent keeps
    its reservation held and does not write the credit row. So an async
    settle that overruns opens a window of the kind the fast path's own
    overruns do (below): until the drain books it, grants and Python's
    reservations read headroom too high by the overrun. #1545 proposes 95%
    booked within 5 seconds and all within 60; today's drain runs every
    five minutes, with 300-second leases. The lease allowance's bound does
    not change: the intent's hold stays in `reserved`, outside every lease.
  - **The debt mark comes with the booking.** The drain books through
    `typed_finalize_atomic`, the transaction `CreditDebt`'s `money`
    configuration models as Python's settle (§5.1). Once step 4 puts the
    mark in that transaction (§8), a drained settle sets it as a synchronous
    one does, and not before the drain books it.
  - **Its `pending` is not the fast path's settled.** Async answers
    `pending` until the drain has booked the charge, since a booking it
    accepted can still fail, visibly. A settle the owner takes is answered
    as settled once its publish is acknowledged before the owner's cutoff
    (§4.5): the lease's order then makes that record the winner, and the
    auditor books it, unless the record is lost (§4.8, Retention)
    (`TerminalOrder` checks that what the owner told a gateway is what gets
    booked, `AckedOwnerTerminalWins`). One acknowledged
    later is answered `recorded`. The two never answer the same request. But
    async also adds `GET /v1/settlements/{id}`, read from Spanner's rows,
    and a fast-path authorization has none until the auditor books it. If
    clients come to read the settlement object, the fast path needs a way to
    answer it (§9).
  - In shadow, Python's answers can carry async's fields, and its 202, where
    the owner's cannot, since Python offers async only outside leases. The
    comparator leaves the fields out, and compares such a request by its
    booked outcome (§8).
- **Prices are the authorization's** (#1521, merged 2026-10-04; the
  enclave's half, quill-cloud-proxy #459, is open). Joseph decided on
  2026-10-03 that a request is billed at the prices in effect when it was
  authorized. Python does so wherever an authorization has a pricing
  snapshot to bill from: a Stage D stream, on credits, with no fee, markup,
  custom or video contract (`billing_pricing_snapshot` in `stage_d.py`).
  - Its other requests are priced at settle from the catalog as it then
    stands, with the tariff schedule read as of the authorization's creation
    (`effective_at=authorization.created_at`). So a scheduled price change
    between authorize and settle changes nothing there either. Those
    requests differ from the authorization's prices only when the catalog's
    entry for the endpoint is itself replaced in between, by the hourly
    refresh or a deploy.
  - Authorize's answer says which rule applies, in
    `candidate_cost_reporting`. With #459, where it is true the enclave
    computes the charge itself from the served candidate's prices, reports
    it in the response's usage after a bounded wait for the settle, and
    logs a mismatch if the settle's answer disagrees.
  - The fast path prices every charge from the envelope (§4.4). For a
    request inside Python's predicate that is the decision. For the others
    it takes, the requests that do not stream and those with a receipt fee,
    it extends the decision: #1521 left them on the catalog. The extension
    is proposed because a charge priced from the envelope is deterministic
    and can be repriced from its archived inputs (§4.8). It is Joseph's call
    (§9). The alternative is that the owner prices those requests from its
    current routing snapshot (§4.10), with the schedule as of the
    authorization.
  - So the two paths can differ, for such a request, only when its
    endpoint's catalog entry was replaced between authorize and settle. The
    shadow comparator counts that case apart (§8): the same usage and
    tariff time, another catalog version. Any other difference in a charge
    is a mismatch.
  - Requests that name the priority or auto service tier stay synchronous
    (§4.11): their price depends on the tier the provider reports. A request
    that names none is sent as `default`. If its settle reports the priority
    tier all the same, the owner bills the envelope's price, records the
    reported tier, and raises an alert. Python would bill the priority
    price, so the comparator shows it as a mismatch, which it is.
  - Python reads its clock twice. Authorize prices the estimate and the
    snapshot at one reading (`pricing_effective_at`) and stamps the
    authorization at a later one (`created_at` in `authorize_atomic`), which
    is the one a settle outside the predicate prices at. A request
    authorized across a scheduled tariff change is therefore held at one
    price and billed at the other. The envelope has one reading. Python
    should too: a standalone change (§8), which #1542 makes by storing the
    pricing instant as the authorization's `created_at` on both of
    authorize's paths. Until it lands the comparator counts that case apart
    as well.
  - The compiled service sends `candidate_cost_reporting` by Python's
    predicate. Where it is true, its charge has to equal the enclave's own
    figure to the microdollar. Python generates and checks golden vectors
    for that (`tests/fixtures/usage_cost_vectors.json`), and #459 has the
    enclave check the same file. They are the compiled service's pricing
    test too.
  - A settle's answer carries its cost whenever its record has one, a
    `recorded` answer included (§4.5). A cost it does not have is left out,
    never sent as zero. With #459 the enclave reads a missing cost as
    unknown and a zero as free; before it, the field is a plain integer.
  - #459 also stops a refund from following a settle attempt, which
    today's enclave can send. On either path the first terminal in order
    wins (§4.5), so such a refund loses to a settle that was recorded, and
    wins over one that was not.
- **A frozen billing snapshot** (`billing_snapshot.py` and
  `docs/async-settlement-billing-v1.md`, #1390, merged 2026-10-06). It is
  dormant: nothing calls it yet. `build_snapshot` freezes an authorization's
  effective prices, `evaluate` prices final usage from them with no catalog
  read, and a canonical hash names the snapshot. Its arithmetic is the
  charge Python commits today, each component rounded half up and the last
  tier taken when none matches, and 759 cases pin it. The enclave's Go
  evaluator (quill-cloud-proxy #393, merged the same day and dormant too)
  checks the same cases, from a byte-identical copy of the file.
  - **It is a pricing contract the compiled service can share.** The fast
    path prices every charge from the envelope (§4.4). For a request in
    v1's cohort, the envelope's prices can be a v1 snapshot and the owner's
    charge v1's `evaluate`, with the compiled service passing v1's cases as
    well as `usage_cost_vectors.json` (above). The owner, Python and the
    enclave then share one arithmetic and one test of it.
  - **Its cohort is narrower than the fast path's.** v1 takes the OpenAI and
    Anthropic adapters on `chat.completions` and `responses`, with ordinary
    catalog markup in the rates, no request fee, receipt, or app or custom
    markup, and only the default service tier. The fast path also takes
    requests with a receipt fee, and standard routes through other adapters
    (§4.11). Their envelopes carry what v1 cannot express yet, and the owner
    prices them by Python's rules, which `usage_cost_vectors.json` and the
    comparator check.
  - **v1 refuses requests under leases.** For pricing, that exclusion is
    about who settles, not the arithmetic. A version for the fast path
    changes its eligibility, not its sums. Which version the envelope
    carries is decided with the envelope's prices (§9).
  - **#1545 freezes its cohort's prices at authorize, streamed or not.** If
    it ships, Python itself prices an opted-in request that does not stream
    from the authorization's prices: the basis this design proposes for the
    fast path (§9).
- **How far a request can outrun its hold.** An authorization carries two
  figures (fast-admission-e2-decide.md §5, "The two figures"). The estimate
  is the spend ceiling: the priciest candidate's price of the estimated
  input plus the caller's output budget (`max_tokens`, else
  `max_completion_tokens`, else `max_output_tokens`, else 512:
  `outputTokenEstimate` in the enclave, `output_estimate` in Python). The
  hold, the credit reservation, is the same price at most
  `HOLD_OUTPUT_TOKENS` (16,384; `authorize_candidates.hold_output_tokens`,
  the evaluator's `HoldOutputTokens`) output tokens for a catalog text
  route, a stream's included; for a user-provided model, partner billing
  and a video it is the estimate. A catalog text route's settle bills what the provider reports,
  capped at neither figure (a video's, a user-provided model's and
  Polyphemus's settle are held to the estimate), and nothing in authorize
  bounds that charge (cache-creation premiums and counts above the budget
  settle in full), so an in-flight request's uncovered cost,
  `max(0, actual - reservation)`, has no bound of its own. The split
  raises it by at most the estimate minus the reservation against a
  single hold at the estimate (a candidate cheaper than the priciest can
  pass 16,384 tokens without passing the reservation). With the input
  estimate exact, a charge can still pass the estimate
  (quill-cloud-proxy `29be0fdd`, quill-router `7ea04fa7`):
  - **The ceiling sent to the provider is above the estimate.** With no
    caller limit, adaptive-thinking Anthropic models are sent 32,000 tokens
    (#440), about sixty times a 512-token hold, and OpenAI-compatible
    upstreams are sent no limit. With a caller limit and a thinking budget,
    the enclave sends the budget plus the limit
    (`anthropicMaxTokensForThinking`): a limit of 100 with high effort
    becomes 8,292. Image-capable Gemini models are sent no ceiling whatever
    the caller named (`vertexGeminiPayload` deletes `maxOutputTokens`).
  - **Some output is billed outside the ceiling.** Sakana's Fugu bills its
    orchestration tokens beside the caller's limit
    (`openAIStreamUsage.outputTokens` adds `orchestration_output_tokens`).
    A `prediction` is forwarded on the OpenAI-compatible path, and its
    rejected tokens are billed as output.
  - **The stream cap counts relayed bytes, not billed tokens.** The enclave
    ends a stream when its own meter reaches the hold (`cap_reached`, with
    `QUILL_TERMINATE_AT_CAP` on in every GCP region; elsewhere the heartbeat
    above the cap is rejected, which ends the stream too). That meter is the
    bytes it relayed, divided by four (`stageDMeter`). The settle prefers the
    provider's count (`terminalUsage`), which includes reasoning the provider
    billed and did not relay. So the cap bounds what the client received, not
    the charge.
  - **Some input is billed above the input rate.** A cache write bills 1.25
    times it (`pricing.py`). On a few endpoints a cache read does too
    (`openai/gpt-oss-120b` on SiliconFlow: 79,125 against 52,750 microdollars
    a million). An estimate just under a price-tier boundary reprices
    everything when the real count is just over it.

  **The amounts are today's.** The hold is the same estimate and the settle
  the same charge on both paths. Today an overrun is taken from the balance:
  12.2% of settles, $45.57 a day, 96% of it in 0.7% of settles (§1). On the
  fast path it is booked beyond the lease's allocation (§4.2) and taken from
  the balance in the same way. No ceiling bounds it on every endpoint, as the
  list shows: a request overruns by whatever its provider bills.

  v29 to v31 tried to make an overrun impossible, by admitting only requests
  whose hold covers what the provider can bill. That is withdrawn, for two
  reasons the reviews of v30 and v31 made plain:
  - It needs every endpoint's billing behaviour to be known. Each round
    found endpoints the conditions missed, faster than conditions could be
    written. The alternative, an allow-list of endpoints proven in shadow,
    would still leave out every request that asks for reasoning or names no
    limit. That share is unmeasured, and coding agents commonly do both.
  - Pricing every hold at its provider's ceiling does not scale. A request
    with no limit would reserve about sixty times what it spends, so a
    workspace's balance would have to cover its concurrency at that price.

  **What differs is who sees an overrun, and when.** Today a settle and the
  next authorize meet on the credit shard the hold was taken from, so an
  overrun that empties that shard refuses the next request against it. (A
  workspace's other shards, if it has any, go on spending until step 4's
  debt mark exists, §4.7.) On the
  fast path a lease absorbs an overrun it has room for. One it has no room
  for is reserved in Spanner by whoever records it (§4.2). So:
  - **Spanner sees an owner's overrun one write after the owner does,** or
    two when a write for that lease was already in flight. The owner issues
    the write when it decides the terminal, and holds nothing for it. Until
    it lands, grants, and Python's reservations for the same workspace's
    synchronous requests, read headroom too high by the overrun.
  - **If that write does not land,** because the owner died or cannot reach
    Spanner, the overrun reaches Spanner when the auditor books its record.
    That is the one place where the window is the auditor's lag (§4.8).
  - **A front door's overrun** is in Spanner with the append that records
    it. The full record's publish comes before that append, and a settle
    that fails either one is retried by the gateway. Today a settle whose
    booking is declined is kept as a durable intent, and its overrun reaches
    the balance only when the outbox finalizes it (§4.2).
  - **If it takes the workspace into debt,** the write that reserves it sets
    the mark (§4.7). Python refuses at once, as it will on today's path.
    Other owners stop once their next question about it is answered (§4.7).
  - **So the fast path adds two windows to an overrun:** the one write, or
    the auditor's lag when that write is lost; and then, for other owners, the
    time to that answer.
  - **In that window** the workspace's other leases go on admitting. The
    holds open under its leases never exceed the trust allowance, since a
    lease's remaining allocation is never less than its open holds (§4.2).
    What they can charge is what those leases reserve, plus overruns, each
    reserved in turn. Holds that end below their estimate free room that is
    admitted again, so the estimates admitted in the window can add up to
    more than the leases reserve. The charges cannot.
  - **In total,** a lease's money is let again only after at least that much
    usage is booked, so a balance buys the same number of holds on either
    path, and each can overrun by the same amount. The windows add what is
    admitted against headroom an overrun had already spent: no more than
    the overruns then waiting for their write.

  The allowance bounds leases. The same workspace's synchronous holds are
  bounded by headroom, as today. A tier's exposure through leases is its
  allowance times the largest ratio of bill to hold it can route to, and §9
  sizes allowances that way, not from honest traffic.

  v32 called the window "today's, unchanged", and v33 said the allowance
  bounded it whatever the delay. Both were wrong while an overrun reached
  Spanner only when the auditor booked it: until then grants and Python read
  headroom that was already spent, and a lease whose reservation an overrun
  had used up counted as no exposure while its other holds were open. The
  shortfall rule removes the second, and shortens the first to the windows
  above.

  **What the trust tier does and does not do.** Leases are for workspaces at
  the tier §4.11 names. That keeps the added window away from a workspace
  that paid once with a card that may be stolen. It does not stop that
  workspace overrunning on today's path, where the balance is the only
  bound. Only pricing its holds differently does (§9).

  Shadow records each settle against its hold, by endpoint (§8).
- **The trust-tier job** (#1484, #1491) selects its candidates from one
  snapshot, in shadow. The trust allowance (§4.2) reads the tier it
  maintains, and nothing in that job depends on leases.
- **Key management at scale** (#1496, merged 2026-10-04) pages the key list
  and deletes keys in bulk. §4.6 says how deletions reach admission.
- **Strict-budget keys** stay synchronous (§4.6). Their per-process admission
  queue, not Spanner, refused two authorizes on 2026-10-03, and its wait was
  lengthened (#1517).

## 5. Invariants

Each has a production check.

1. **Admission bound.** Every fast admission is a hold against a lease whose
   amount Spanner has reserved. In the owner's books, the sum of open holds
   and charges never exceeds the lease's allocation: a charge the allocation
   has no room for raises it first. In Spanner, the stored allocation less
   the consumption booked is never less than the open holds (§4.2). Returns
   lower the allocation, per donor, before anything is released.
2. **Conservation.** The per-shard identity in §4.7 holds after every booking.
   Each checkpoint record equals the terminals its owner published with lower
   sequence numbers.
3. **One terminal per authorization.** The owner decides what it takes, and
   publishes only winners, so log order agrees with it. A terminal it does
   not take, because it is unreachable, past its cutoff or gone, goes to the
   drain log in Spanner, as do a draining lease's reaps. The first terminal
   in the lease's order wins: owner records up to the stored boundary S,
   then the drain log.
4. **No charge lost.** Every terminal is in the log or the drain log before it
   is acknowledged.
   A draining lease keeps its reservation until the auditor has applied a
   tick published after every hold it could have admitted has ended. A lease
   whose records wait unread, or show a gap, does not close by the ordinary
   path. A record at the end of its log that is lost to the auditor is the
   exception (§4.8, Retention).
5. **No charge invented.** Only boot-signed settles, and reaps at the last
   validated heartbeat's snapshot, charge.
6. **No lease is reused after its owner stops.** A new owner gets a new lease.
   An owner process uses only the leases it was granted, and none it has let
   go (§4.3).
7. **Ownership is routing, not safety.** Two owners can never spend the same
   reserved money.
8. **Key caps.** Capped keys are served synchronously. A new cap takes effect
   only after every fast hold of the key is booked.
9. **A workspace turned off** is admitted no more within the state cache's
   maximum age, whether for a pause, a trust downgrade or a switch out of fast
   mode. One marked in debt is admitted no more once an owner's question about
   the mark is answered (§4.7). The holds
   open under a workspace's leases stay within its trust allowance.
   Spanner's headroom counts an overrun a lease had no room for once the
   write that reserves it has landed: its owner's, the auditor's booking
   behind that, or a front door's append (§4.2). In money, a workspace's
   exposure through leases is what they reserve plus what their requests
   overrun their holds by.
10. **Renewals and bookings are conditional:** renewals on lease state and
    epoch, bookings on the auditor's commit version. A replayed booking
    changes nothing. A replayed renewal extends the expiry of an open,
    unrevoked lease, as its original did, and changes nothing else.
11. **Debt marks every shard.** No credit shard is negative unless every
    shard row of the workspace is marked in debt. A marked row refuses
    reservations and grants at once, and open leases stop admitting once
    their owner's next question about it is answered.
12. **Latency** is stated as percentiles. Excursions take the documented
    fallback or a 503.

**The windows Target 4 allows:**

- the time to an owner's next answer about debt (§4.7);
- the state cache's maximum age, for a workspace turned off. Before that, a
  pause, a revocation or a trust downgrade has the time until the enabler turns
  the workspace off: mostly its next run, which its schedule has every quarter of
  an hour. Where one run would turn off too many workspaces for facts like the
  trust downgrade, its guard turns off none of those and waits for an operator
  (`fast-admission-widening.md`);
- a clock wrong, or stepped, by more than the skew allowance, which could let
  an owner admit or decide after its lease drains;
- overruns: a settle above its hold, by whatever its provider bills (§4.13).
  It is booked in full, as debt when the balance cannot cover it (§4.7). The
  amounts are today's. Spanner sees an owner's within one write of the
  owner deciding it, or two behind a write already in flight, or when the
  auditor books it, if the owner's write was lost with its owner or to an
  outage. It sees a front door's with the append that records it, after
  that record's publish. Other owners stop, when it means debt, at their next
  answer about it;
- requests whose gateway could not reach the log within its retry budget
  (§4.8);
- an owner record received after a tick that reaped its hold, which only
  loses, as Decision 70 allows;
- a drain-log settle committed between the owner reaper's read and the
  reap's publish, after which the reap, an owner record, comes first. That
  is milliseconds ordinarily, and as long as the lease's queue is held back
  when an earlier publish is failing (§4.5). Decision 70 covers it, as it
  covers today's reaper race.

### 5.1 What is model-checked

Joseph asked on 2026-10-03 for TLA+ in the plan. The protocols are specified
in TLA+ and checked with TLC before the code that implements them is written
(§8). The specs live in `proofs/`, beside the three there today, and CI's
`proofs` job checks every one on every pull request (`proofs/check.sh`).

| Spec | Protocol | Invariants above |
|---|---|---|
| `LeaseLifecycle` | One lease over time: renewals and their answers, the owner's cutoff, revocation, expiry, the owner's last record and its draining write, draining and close, with clocks that differ by up to the skew allowance; a process that restarts; a hand-off; a stop that reaches owners through the state cache; the drain's end condition | The first sentence of 1, the stop half of 9, the renewal half of 10, and the reservation half of 4. It assumes 6 (below) |
| `TerminalOrder` | One lease's records, for a stream and for a request that does not stream: the owner's sequence, its cutoff and publish deadline, the drain log, adoption, the fence tick, the boundary S, reaps by the owner and by the auditor, the release of a stream's hold before its first heartbeat, records stored late, close against appends, and a rebuild from the archive | 3, and 4 for terminals and for streams that ran |
| `AuditorCommit` | The per-lease conditional commit under member takeover, crashes and redelivery; the open holds and snapshots it stores; the checkpoint audit; a raise of the allocation that lands between a member's read and its commit | 2, the reap half of 5, the booking half of 10, and 4 across a takeover |
| `CreditDebt` | Money across leases and credit shards: grants under the range lock and the allowance, a settle above its hold and the shortfall its owner, a front door or the auditor reserves, returns, covering a negative shard, the debt mark, and inflows that repay debt first | The rest of 1, the exposure half of 9, 11, and the per-shard identity in 2 |
| `KeyCapFence` | Adding a cap while leases hold the key's holds: the key-status version, the owners' caches and the enabling condition | 8 |

What the table's short names hide:

- `TerminalOrder` treats the release before a first heartbeat (§4.5) as a
  terminal with outcome `released`. It checks that a hold with a durable
  heartbeat is never released, by a release record or by closing the lease
  over it, and that the enclave of a released hold had given up. Writing it
  showed that the release must ask for no heartbeat issued, not none
  acknowledged (§4.5).
- It also checks that adoption changes who publishes a terminal and not which
  one wins: an adopted record that wins is the drain log's first row for its
  authorization.
- `AuditorCommit` checks Invariant 4 across a takeover, whichever members
  committed in between: a hold's winning terminal is the one stored, a refund
  included, and a hold the log showed with an accepted snapshot and no other
  terminal is reaped at that snapshot by the time its lease closes.
- `AuditorCommit` is written (#1560), with 27 mutants and a guard table.
  Writing it showed §4.8's one guard on every write, one hole at a time: a
  reap without the commit version charges an older snapshot than the one
  stored; a member refused with nothing to commit that does not re-read
  leaves the lease unable to close; a gap declared without the version stops
  the lease for a gap the log does not have; an alert raised outside the
  commit may be on a checkpoint above S; and a gap declared before the
  member commits what it applied hides a fault it found. It also states what
  §4.8 left implicit about a transaction that carries several leases: a
  statement that matched no row is that lease's refusal, and its records
  stay unacknowledged.
  - It models the boundary S: an owner record stored after the fence tick is
    above S, or a duplicate of one at or below it, and either way is
    ignored; its claims are about the records at or below S, and it checks
    that S is stored before any reap or drain-log decision. The log's order
    is not assumed: a record stored ahead of an earlier one shows as a gap,
    and the gap rule is what keeps the earlier one from being skipped.
  - Its audit holds at each checkpoint, raised with the commit that stores
    it (Invariant 2); a fault a member finds while its version is current
    is raised, even on a lease that never drains or that a gap stops; and
    a draining lease closes while the members keep working, unless a gap
    stopped it for an operator.
- `KeyCapFence` is written (#1561), with 8 mutants and a guard table.
  Each condition of Python's enabling rule holds Invariant 8 up alone: the
  grant's version in admission, a checkpoint that applies the change, one
  that shows none of the key's holds open, one the auditor has booked, and
  the draining leases among those that could hold the key.

- `CreditDebt` checks that repayment clears the mark: once a workspace's
  signed sum is no longer negative, no row of it stays marked (§4.7).
  Invariant 11 and the identity alone would pass a workspace that paid and
  stayed blocked, which is the v11 hazard.
- `LeaseLifecycle` cannot check Invariant 6. No rule of Spanner's keeps a
  process from using a lease it was not granted: that is the owner's code.
  The spec assumes it, and its mutants widen it three ways: a later process
  that takes the lease up, an answer that brings a finished lease back, and
  a later process that publishes the lease's last record. They break its
  single-writer claim, which is Invariant 7 for one lease, the allocation,
  the first sentence of Invariant 1, and the reservation half of Invariant 4.
  So what the spec
  shows of 6 and 7 is what rests on them, not that they hold. In the model
  the epoch conditions on the owner's writes then hold up nothing, and its
  guard table says so.
- Writing it showed rules the design had not stated, which §4.2 and §4.3
  now do: the one above; that a process's epoch changes when it restarts;
  that a late answer to a renewal never brings a lease back; that a forced
  exit stops admitting before it cuts its chunks; and that the owner's
  draining write is conditional on the lease being open. It also showed
  that Invariant 10's "replays change nothing" was false of a renewal.
- `LeaseLifecycle` has no money in it. Leases interact only through money,
  and a model with two leases, grants, returns and the allowance beside the
  clocks passed thirty million states without finishing. So it models one
  lease with every hold one unit, and the amounts are `CreditDebt`'s.
- `CreditDebt` has to model a settle above its hold, or the exposure half of
  Invariant 9 means nothing. Its grant reads the rows as they stand, and one
  of its owners stops without a final checkpoint. Its claims are §4.2's two:
  - a lease's remaining allocation is never less than its open holds;
  - headroom counts an overrun its lease had no room for, except while the
    owner's write for it is in flight or waits behind one, or was lost with
    its owner or to an owner cut off from Spanner, and the auditor has not
    yet booked the record. The model has to carry those exceptions as
    state, so that the claim says exactly when it may fail.

  The first claim has to hold in every one of those states: it may not lean
  on the owner's write. So one configuration has an owner that never
  writes. The claim counts holds in the log's sense (§4.2), so the model
  keeps the owner's decided records apart from the stored ones: its owner
  can die with a suffix of them unstored, and those holds' settles then
  arrive through the drain log. Its auditor applies whatever the log
  holds: the gap rule (§4.8) is `AuditorCommit`'s, and with it a broken
  order would stop the lease, not misbook it. Its mutants include an
  auditor and a front door that each skip the raise, an owner that admits
  against room a terminal freed before its publish was acknowledged, and a
  log that stores a later record without an earlier one, each of which
  must break the first claim; an owner that skips its write, which must
  break only the second; and an owner's raise that lands after the lease
  has closed, which must break §4.7's identity.
- `CreditDebt` is written (#1549), with 36 mutants and a guard table.
  Codex's reviews of it added claims for eight sentences of the design:
  money coming in repays debt first, the lowest shard first and each at
  most to zero; a marked row refuses reservations and grants; an owner's
  shortfall is the lease's deficit, its total rising by exactly what the
  allocation lacks; it lands within two of the owner's writes; the stored
  shortfall total is never more than the owner's; each landing, and each
  terminal the auditor applies, stores exactly the larger of that total
  and the one it carried; a lease's allocation is its grant plus every
  raise, less the returns applied; and a shard's usage is the charges
  booked against it (§4.2, §4.7).
  Beyond the plan above:
  - the larger-of write (§4.2) is a claim of its own, a property of steps:
    the stored shortfall total never falls. The second claim cannot show
    it. While an owner's write is in flight it counts the owner's own total
    as not yet landed, so a late write that lowered the total could pass it;
  - each of four configurations beside the main one is there for a hazard
    the main bounds leave out: `silent`, the owner that never writes;
    `refund`, a third hold, for room that comes back only once its record
    is stored; `money`, Python's synchronous path and a payment, for the
    debt mark; and `two`, a second lease, for the trust allowance;
  - an owner process that has died, and still admits after its lease's
    boundary, breaks the first claim. Two checks of `Admit` stop it, that
    the lease is open and that the owner is reachable, and either alone is
    enough, so neither looks needed until both are removed. That pair is
    one of nine in its guard table.
- In `LeaseLifecycle` a pause stands for every stop that reaches owners
  through the state cache: a trust downgrade and a switch out of fast mode
  travel the same way. The debt mark does not (§4.7), and the spec has no
  bound for it. Its mutants are an owner that admits on
  a view older than the cache's maximum age, and one that ignores what the
  view says.
- `TerminalOrder` does not need the lease to be marked draining after the
  owner's cutoff, as its first draft assumed. It needs the fence tick to come
  after the publish deadline. `LeaseLifecycle` shows the cutoff comes first
  anyway, for admission's sake.
- No spec shows that a lease's owner ever reaches its cutoff. The specs'
  liveness assumes it. §4.2 provides for it: an owner that cannot renew, or
  cannot publish for longer than the expiry window, stops renewing. That is
  a rule about unbounded time, which these bounded models do not hold.
- `LeaseLifecycle`'s one pause is never lifted. The debt mark is a stop that
  heals (§4.7); a stop that comes and goes is outside its bounds.

**Rules `proofs/` follows today, kept:**

- Each spec names its invariants one by one in its `.cfg`, with no state
  constraint. Its bounds are small and stated, with what each bound leaves
  out.
- Liveness is checked where the design promises progress: a draining lease
  whose records can be read closes, and an acknowledged terminal is booked.

**Rules that are new here:**

- **Mutants are checked, not described.** A spec's header used to record its
  guard deletions as prose, run by hand. Now each mutant is one replacement
  in the spec's text, listed in `proofs/manifest.toml` with the one invariant
  or property it must break. `proofs/check_mutants.py` checks the mutated
  spec against that claim alone, and passes the mutant only when TLC reports
  it violated. A parse error, an evaluation error, a timeout or no error
  fails it. `proofs/check.sh` runs it, so the `proofs` job does.
  - Every invariant and property in a spec's `.cfg` needs a mutant that
    breaks it. A claim nothing can break is not yet shown to say anything.
  - The runner tests itself first, on a small spec: a mutant that breaks
    nothing, one named for the wrong invariant, a syntax error and an
    evaluation error must each fail.
  - The hand-run notes of `AutoRefillHandoff` and `SurfaceCutover` are now
    manifest entries, each with a liveness mutant it lacked.
  - The guards with mutants include the owner's cutoff, the boundary S, the
    commit version, the close's read of the drain log, the debt mark and the
    key-status version.
  - Also: releasing without checking for a durable heartbeat, releasing a
    hold that is not a declared boot's stream, dropping open holds from the
    auditor's stored state, and an inflow that repays the debt but leaves the
    marks set.
  - A guard whose removal breaks nothing is either unnecessary or not
    modeled. Each new spec has a guard table (#1515): a row for every
    condition of every action, with the claim its removal breaks or the
    reason it breaks none, and CI sweeps each row again when `proofs/`
    changes. A change worth naming that breaks nothing is listed in the
    manifest as a survivor, and the runner checks that it still does.
- **The assumptions are stated, each with a mutant that widens it.** Each
  spec's header lists its own. Across the specs they are:
  - the bounded skew. Widening it must break Invariant 1;
  - the state cache's age. An owner admitting on a cache older than its
    maximum age must break Invariant 9;
  - that a process uses only the leases it was granted (Invariant 6, §4.3).
    A later process that takes a lease up must break the single-writer
    claim, an answer that brings a finished lease back must break the
    first sentence of Invariant 1, and a later process that publishes a
    lease's last record must break the reservation half of Invariant 4;
  - the margin within which Pub/Sub's servers agree, on which a refill's
    completeness rests (§4.8). An archive reported complete while a record
    received before the tick is missing must break Invariant 4;
  - that a publish the owner issued before its cutoff is acknowledged only
    within its deadline, and the fence tick is published only after it
    (§4.5). A tick before the deadline, or an acknowledgement after it, must
    break Invariant 4;
  - that a boot which declared the stream-open heartbeat has reached the
    owner with it, or given up, by the time the first-heartbeat allowance
    elapses (§4.5). An allowance that elapses sooner must release a live
    request;
  - that the log stores a lease's records in the order its owner decided
    them, under one ordering key (§4.2). A log that stores a later record
    without an earlier one must break §4.2's first claim;
  - that a reap charges at most its hold's ceiling, since a heartbeat's
    running charge is capped there (§4.8), and that what it charges above
    the hold is raised in the reap's own transaction (§4.2). A reap above
    the hold without that raise must break the same claim;
  - that Pub/Sub gives a member every record of a lease not acknowledged, in
    the order stored (§4.8). Redelivery that skips one must break Invariant
    4;
  - that a checkpoint shows the cache version its owner applies and the
    key's holds open in its books (§4.6). A checkpoint ahead of its owner's
    cache must break Invariant 8.
- **The manifest ties each spec to its code.** A spec's shadow is a pure
  module with property tests that drive it through the spec's actions and
  check its invariants. The manifest gives each spec a state, which the
  runner checks against the files the entry names:
  - **Planned:** the code is not written. The entry names where it will go,
    and the job fails once that path exists. So the change that first
    creates the code must also name the spec's code and its tests.
  - **Implemented:** every code and test path the entry names must exist.
    Deleting either while the spec runs on fails the job.
  - **Orphaned:** the code was deleted. The entry names the spec that
    replaces this one, and the job fails once that spec is there.
    `RegionalQuotaLease` is in this state: its module and its test went with
    the pilot (#1418), and the spec has run in CI since, modeling code that
    is gone. It is deleted when `LeaseLifecycle` lands, and its header's
    lessons on vacuous guards move to a README in `proofs/`.
  - The check is of existence. Whether a test follows its spec is for
    review, and so is where the code went: a change that implements a
    modeled protocol anywhere but the path its spec names is refused there.
  - `LeaseLifecycle`, `TerminalOrder` and `AuditorCommit` are shadowed by
    the owner's and the auditor's state machines in the Go service, which
    lives in this repository under `fastpath/`. So the `proofs` job can see
    its tests, and one pull request can change a spec, its shadow and the
    code. Each planned entry names a package of its own,
    `fastpath/internal/` and the spec's name in lower case, so the three
    become implemented one at a time, each when its package first appears.
  - `CreditDebt` and `KeyCapFence` are shadowed in Python. The code around
    them exists today, so each names a new pure module that holds its rules:
    the debt rules, and the check that enables a cap. The step that changes
    those rules (§8) creates the module, and the existing primitives call
    it.
- **Recorded traces are replayed through the shadow.** In the spike and in
  shadow, a trace recorded from a real lease is fed to the shadow's
  transition function, which checks that each step is one of the spec's
  actions and that the invariants hold after it. TLC is not fed traces.
- **A protocol change changes its spec first,** in the same pull request as
  the code.

**What this proves, and what it does not:**

- TLC visits every reachable state of a small instance, such as two owners,
  two leases and a few authorizations. That is exhaustive for the instance
  and is not a proof for every size.
- It does not replace reading the code and the contracts. Several of the
  reviews' findings (§11) were not interleavings: the reap's fee layer,
  payments that never cleared the debt mark, the declaration with nowhere to
  live, the 1 MBps limit per ordering key, the enclave's retry queue and
  first-heartbeat exception, and the key row that raises. A spec catches a
  missing writer only if that writer is an action in the model.
- A Spanner transaction is one atomic action in the specs, so lock order and
  wound-wait (v10, v11) are outside them. The emulator and the contention
  tests cover those.
- That only boot-signed settles charge (Invariant 5) is a signature check,
  which no spec models.
- The switch between speculation and the fast path (§4.13) is not in the
  five specs. It is specified with speculation's real permits.
- Latency, load and the arithmetic of real amounts are outside the specs;
  the benchmark and the property tests cover them.

## 6. Latency and load

| Step | Estimate |
|---|---|
| Gateway to front door, same region | 0.5-1 ms (more from AWS, Azure) |
| Front door to owner | about 0.5 ms |
| Boot signature, caches, routing evaluation | 0.2-1 ms |
| The hold, in memory | microseconds |
| Sign the envelope, reply | under 0.3 ms |
| **Total** | **about 2-3 ms p50** |

**Spanner load** is grants, renewals and the auditor's bookings:

- renewals and bookings are each about one transaction per active lease every
  few seconds, batched across leases;
- an owner's shortfall writes (§4.2) are one at a time for a lease. That
  bounds how many are in flight, not how often they happen: a lease pays
  one for each overrun that finds it without room, and its buffer is what
  makes that rare. How rare is not known. If only the 0.7% of settles
  that carry 96% of overrun dollars today (§1) found their lease without
  room, that would be about 170 writes a second for the hottest workspace
  at 100T. But where the dollars are does not say how often a lease runs
  out: two ordinary overruns can use up a buffer sized for one, and a large
  overrun leaves the lease's later ones a write each until its holds end.
  So 170 is a projection, and the benchmark measures the rate on that
  workspace's real mix (§8);
- a front door's raises add no commit: each is inside an append it makes
  anyway;
- a workspace hot enough for K shards adds K leases;
- so commits grow with leases, and with the overruns a lease's buffer does
  not cover, not with requests otherwise. Row writes do grow with requests.
  Winners are
  packed one row per lease per commit, so what grows is the request records:
  about two rows per generation, about 66,000 a second at 100T;
- at about 2,000 row writes a second per node, a multi-region figure, that is
  about 33 nodes of the `nam6` instance (`infra/spanner_trusted_router.tf`).
  At $3.705 per node-hour, that is roughly $90,000 a month, or about 2% of the
  routing margin. Moving
  request records to ClickHouse (§9) removes it.

**Pub/Sub load:**

- about 1 KB of money records per generation: a settle and about three
  heartbeats, about 250 bytes each, plus checkpoint records and ticks;
- a lease's records share one ordering key, limited to 1 MBps, so a lease
  carries about 1,000 generations a second. The hottest workspace, about
  24,000 a second at 100T, needs K of about 25 to 30;
- the full request records go to the unordered topic, which has no per-key
  limit;
- the pre-first-byte heartbeat waits for its publish, as it waits for a
  Spanner commit today.

**After an owner crash,** its leases' streams stop at their next heartbeat
and settle into the drain log within one heartbeat interval. For 2,000 open
streams on a lease, that is about 200 inserts a second. They are independent
but for the one in eight whose charge is above its hold, which also write
the lease row and one credit row (§4.5). Each
request makes its first settle call itself, so those appends are concurrent.
Only settles that fail go to the enclave's single queue worker, one Spanner
commit each.

The benchmark measures the owner's throughput on the hottest workspace, the
publish latency, and the auditor at the target rate.

## 7. Lessons from the retired regional-quota leases

The September pilot (`git show 44924155^:docs/design/regional-quota-leases.md`;
`docs/incidents/2026-09-26-regional-ledger-grant-storm.md`) was also built on
leases, and was retired on 2026-09-27.

| Pilot failure | This design |
|---|---|
| Every authorization point-read its lease in a Bigtable pinned to us-central1, so europe-west4 read across the Atlantic and timed out | The lease lives in the owner's memory. Fast admission reads and writes no store |
| A workspace went from about 6 to 430 authorizations a minute; grants aborted 94-96%; authorize p50 reached 3.7 s | Grants and top-ups are never on the request path. At most one is outstanding per workspace-region-shard, with a cooldown, sized by rate within the trust allowance |
| The ledger's p99 amplified into a fleet-wide Spanner abort storm | Fast admission never touches Spanner. A sharded workspace never falls back to the synchronous path. An unsharded one falls back behind a per-workspace concurrency cap and a per-workspace-region breaker, and sheds with 503 when that path is saturated |
| Ambiguous leases were quarantined, not guessed back into service | A dead owner's lease is never reused. The auditor drains it from the log, keeping its reservation until its holds have ended |

## 8. Rollout

1. **Measure** commits per generation after #1464 and #1465, and authorize's
   timing fields per region. Measured on 2026-10-03, hour ending 10:00 UTC:
   about 81,500 commits for about 35,800 settles, 2.3 per generation, before
   #1456 deployed.
2. **Gateway load balancer and receipt-key publication** (§4.12), independent
   of the rest.
3. **Model the protocols** in TLA+ (§5.1). A protocol's spec and its mutants
   pass in CI before any code for that protocol is written, in Python or Go.
   `TerminalOrder`, the runner and the manifest are written (#1515), and
   `LeaseLifecycle` on top of them. `AuditorCommit`, `CreditDebt` and
   `KeyCapFence` follow.
4. **Python changes that stand alone:**
   - the heartbeat declarations on `GatewayBoot` and in the registration
     route, stored as sent and replaced on re-registration, a missing one
     meaning undeclared, and the setting that has Python's own rule read them
     (§4.11);
   - the debt mark on every shard, and covering a negative shard at once
     (§4.7), which closes a gap on today's path, with a one-time pass over
     workspaces that already have a negative shard. This rewrites the live
     credit primitives, so it lands after `CreditDebt` passes.
     - Done in the Spanner store, which GCP runs: the debt rules are #1574,
       deployed on 2026-10-07, and the one-time pass is #1575. Applying the
       pass writes production money rows, so it waits on Joseph. The
       Postgres store, which AWS and Azure run, has neither: it reserves
       and settles on a workspace's shard 0 alone;
   - **a shard count that follows the balance**, Joseph's decision, which the
     convoy incident deferred: new workspaces on one shard, splitting as they
     grow, with a one-time consolidation.
     - The first part is done. New workspaces start on one shard since #1529
       (2026-10-04, `DEFAULT_NEW_BILLING_SHARDS = 1`), after a starter
       balance split sixteen ways refused requests it could pay for
       (`docs/incidents/2026-10-04-starter-credit-fragmentation.md`).
     - Splitting a workspace as it grows is still operator tooling.
     - The consolidation #1529 added covers only workspaces of a dollar or
       less created since that day, one workspace a run
       (`scripts/consolidate_starter_credit.py`). Small workspaces created
       between #703 (2026-08-21), which made sixteen the default, and #1529
       keep their sixteen shards in Spanner. Covering (§4.7, #1574) runs
       on their routine overruns until they are consolidated;
   - 503 instead of 402 when a balance's headroom sits in leases, in the
     reserve and in the insufficient-credit precheck (§4.4);
   - the fast-path fact in the speculation issuer's snapshot (§4.13);
   - one clock reading in authorize, for the price and for the
     authorization's timestamp (§4.13);
   - the combined identity in the counter reconciler.

   The declarations, the 503 and the issuer's fact are not protocols a spec
   models, and do not wait for one.
5. **A spike** of the owner, renewals and the auditor on one region:
   - ownership hand-off, and an owner killed mid-stream;
   - the hottest workspace's rate on one owner;
   - Pub/Sub ordering across publishers in one region, the per-key limit,
     record sizes, and redelivery;
   - the auditor's conditional commits while its members change, and what it
     writes: open holds, pending work, bytes, and restoring a lease's state
     on takeover and during draining;
   - traces recorded from the spike's leases, checked against the specs.
6. **Shadow.** Gateways mirror authorize, heartbeat and settle. A comparator
   reports any difference from Python in decisions, per-authorization charges,
   reaper outcomes and records, and in the answer bytes the enclave decodes.
   Python's answer to the same request is the reference for those bytes; the
   error envelopes are also frozen in `tests/fixtures/speculation_v1/`.
   - A charge that differs only because Python priced the request from a
     catalog entry that was replaced after authorize, or across a scheduled
     tariff change that fell between its two clock readings, is counted
     apart (§4.13).
   - Async settle's fields in authorize's answer (#1545) are left out of the
     comparison: Python offers async only to a request outside leases
     (§4.13). A request Python settles through async is compared by its
     booked outcome, the charge and the winner, once the drain has booked
     it: its 202 answer has no counterpart on the fast path.
   - It also records each settle against its hold, by endpoint, and how
     often a lease would have had no room for one. Nothing is gated on it.
     The first figure shows where pricing a hold differently would pay, and
     sizes a lease's buffer; the second is the rate of shortfall writes that
     buffer would leave (§6, §9).
7. **Benchmark gate** (§6), with the rate of shortfall writes on the hottest
   workspace's real mix among what it measures.
8. **Pilot:** Joseph's own workspace, then a few large ones, with kill switches
   per workspace, region and cloud. The first cohort is requests that do not
   stream. Streams join once the enclave sends the heartbeat declaration and
   registrations carry it (§4.11). Python stores the declaration since #1519.
   The grant enforces the trust tier before any workspace but Joseph's own
   is on it (§4.11).
9. **Widen,** once what leases do about a stale trust reconciliation is
   decided (§9): until then a dispute the reconciler has not seen leaves a
   workspace its tier. Then move keyed requests, capped keys, payouts and the
   remaining route types (§4.11) one at a time; then retire the Python hot
   path. The stages of that retirement are in
   `fast-admission-enclave-direct.md`. Widening to every eligible
   workspace, and the stale-reconciliation rule, are decided in
   `fast-admission-widening.md`.

## 9. Not decided here

Decided since, on 2026-12-09
([`fast-admission-terminals.md`](fast-admission-terminals.md) §2): the price
basis, the durable settle copy, heartbeats on the Messages path, keyed
requests, where records live, and one home region for each workspace.

- **Tuning values:**
  - lease sizes and allowances per trust tier. An allowance is sized as the
    exposure it permits: the allowance times the largest ratio of bill to
    hold that the tier can route to (§4.13), not the ratio honest traffic
    shows, and with no buffer assumed. A buffer lets fewer holds fit under
    an allowance, but no rule enforces it (§4.2);
  - the floor of headroom a grant leaves outside leases, and the minimum
    balance for fast mode (§4.7, §4.11);
  - the low-water mark, the top-up horizon and the cooldown;
  - the buffer a lease keeps for its open holds' overruns (§4.2), from
    shadow's figures of bill against hold, by endpoint and request shape;
  - the renewal, checkpoint and tick intervals;
  - the skew allowance, and the reaper's grace;
  - the expiry window, as a multiple of Spanner's observed commit-stall tail
    (§4.5);
  - the first-heartbeat allowance, against the measured authorize-to-heartbeat
    latency, once the enclave heartbeats at stream open (§4.5);
  - the state cache's maximum age, and the shard count rule.

  They come from the spike, the benchmark and the pilot.
- **Keyed requests on the fast path** need a durable per-scope claim. It is a
  later step.
- **Enclave changes (quill-cloud-proxy), Joseph's call:**
  - a durable settle outbox, which would close the loss in §4.8;
  - a heartbeat at stream open, which the release of a stream's hold before
    its first heartbeat waits for (§4.5);
  - heartbeats on the Messages path (`serveMessages`), which would bring
    streaming `/v1/messages` onto the fast path (§4.11);
  - declaring heartbeats, and later the heartbeat at stream open, in the
    Stage D boot registration, which fast streaming admission requires
    (§4.11);
  - the retirement phase in §4.12, without which gateway scale-in stays
    scale-out only.
- **Whether holds should cover the bill,** Joseph's call. A hold is an
  estimate, and a settle can pass it several ways (§4.13). That is true on
  both paths and is not changed by this design. The choices:
  - leave it: an overrun becomes debt. Once step 4's debt mark exists, the
    workspace is stopped when the overrun is booked. Today, on a workspace
    with more than one shard, it is not: the debt stays on one shard and the
    others go on spending (§4.7);
  - price the hold at the provider's ceiling for workspaces below some trust
    tier. That bounds what a new workspace can overrun, at the cost of fewer
    concurrent requests for it. It needs the enclave to state, in authorize,
    the ceiling it will send for each candidate, since the ceiling depends on
    the model that authorize itself chooses;
  - raise the estimate only where the measured overruns are: 96% of overrun
    dollars are in 0.7% of settles (§1).
- **The price basis for fast-path requests that Python prices from the
  catalog,** Joseph's call: requests that do not stream, and those with a
  receipt fee (§4.13). This design proposes the envelope's prices for them
  too, which extends the decision of 2026-10-03. The alternative keeps
  them on the catalog as it stands at settle. If #1545 ships, Python prices
  its own opted-in cohort, streamed or not, from the authorization's prices
  (§4.13).
- **Whether fast-path requests answer async settle's settlement object**
  (#1545), if clients come to read it. The owner answers as settled a
  settle whose publish was acknowledged before its cutoff, and the status
  endpoint reads Spanner, which has no row for a fast-path authorization
  until the auditor books it (§4.13).
- **Where request records live at 100T:** ClickHouse rather than Spanner
  (§6). Tried first on the Postgres planes, where the readers and the
  verifier are built: `records-to-clickhouse-postgres-planes.md`.
- **The trust tier that allows leases.** It is 3 at first (§4.11). Lowering
  it widens who is on the fast path and who can reach the window in §4.13.
- **What leases do about a stale trust reconciliation.** The watermark is
  provider-wide and ordinarily up to 45 minutes old (§4.11). A lease's own
  age limit has to be sized against the reconciler's failures: a retried
  webhook, a run against the wrong environment, which writes no watermark at
  all, and a workspace at its tier by override, which has nothing to
  reconcile and must count as fresh.
- **Home-region assignment** for workspaces whose traffic moves between
  continents.

## 10. Not in this design

Sharding ClickHouse (decided later), and Spanner topology for the system of
record.

## 11. Review history

- **v1 (2026-10-02)** kept per-request state in admission-node memory. Codex
  found 14 problems; Fable confirmed them and found 7 more.
- **v2** moved money into a per-region TigerBeetle ledger. Codex (7 P1, 5 P2)
  and Fable (4 P1, 9 P2, 6 P3) found:
  - unowned scopes and unsafe fallback;
  - a terminal ID broken by Stage D;
  - late settles and refunds against posted heartbeats;
  - rollup conflation and missing headroom accounting;
  - incomplete keys, returns and payouts;
  - unrecoverable records and sweep-only revocation;
  - an ungated loss bound, plus operations errors.
- **v3** answered those. Codex (5 P1, 6 P2) and Fable (3 P1, 7 P2, 5 P3) found:
  - a second terminal ID for late settles;
  - indistinguishable voids, so a loser could report the wrong outcome;
  - an overrun leg that was not one chain, with headroom released before debt
    was repaid;
  - no expired-state transitions;
  - a settle payload published after the ledger;
  - recovery that double-booked rolled-up charges;
  - ownership that moved with key or route changes;
  - and, among the P2s, shard targets, the key accounting domain, rollup and
    return ordering, durable heartbeat state, epoch enforcement and record
    revisions.
- **v4** answers each in §§4-9:
  - the claim transfer with the kind in its user data;
  - the known-amount overrun and repay transfers;
  - the expired-state rows;
  - intents before the ledger;
  - archive completeness tied to fences;
  - scope claims for both paths;
  - a key ledger with its own sink;
  - FIFO donor rows and sweeper ordering;
  - versioned records.

  TigerBeetle semantics were re-checked against its documentation for this
  version: balancing to zero on 0.16 and later, non-zero single-phase amounts,
  combined balancing flags, and closed accounts accepting only voids.
- **v5.** Codex (5 P1, 6 P2) and Fable (1 P1, 5 P2, 5 P3) found these problems
  in v4:
  - expiry and underrun settles released headroom while debt was outstanding;
  - after a failed child leg, the other path could still claim an attempt ID;
  - an expired-state settle could race a heartbeat's new hold;
  - scopes that existed only in Spanner were unprotected when a workspace
    entered fast mode;
  - a cap could be added while uncapped usage was still unbooked;
  - returns raced refunds, and negative deltas had no allocation;
  - fences had no exact archived cut;
  - post and void codes, leg IDs, version floors and heartbeat replay were
    unspecified;
  - and the ledger's growth was unbounded.

  v5 answers them:
  - Heartbeats leave the ledger, and the reaper books snapshots at the
    deadline, as today; Decision 70 stays. Nothing is charged before a
    terminal, so nothing is reversed.
  - Every admission and return repays debt first.
  - Each scope gets one claim, linked into its admission, with
    `A = H(scope, nonce)` and no attempt counter.
  - Workspace modes have an atomic check in Python and a backfill of retained
    scopes.
  - Cap activation waits behind a marker and a fence.
  - Per-workspace pools let rollups release returns from archived counters.
  - Fences come from the archived change stream.
  - Every leg has a deterministic ID, versions are pinned, and clusters rotate.

  One correction to v4: from 0.16.0, single-phase amounts may be zero.
- **v6.** Codex (8 P1, 1 P2) and Fable (1 P1, 6 P2, 7 P3) found these problems
  in v5:
  - the reaper could act on a stale view of the log, reaping live streams,
    acknowledged renewals, durable settles and the final settle at the end of
    life;
  - one shard took all usage while reservations drained elsewhere, so Python
    could spend headroom twice;
  - an archive cut could split a linked chain;
  - lowering a cap left the old allowance spendable;
  - a terminal winner that was never archived could not be rebuilt;
  - a cluster could retire with expired, unsettled holds;
  - entering fast mode needed an unindexed backfill and a keyed outage;
  - replays were answered 409 where today returns the original;
  - and the rotation's copy, grants, sinks and reader were underspecified.

  v6 answers them:
  - The reaper consumes the whole log, acts only at the deadline plus 60 s and
    while current, and completes durable intents instead of reaping them.
    Heartbeats carry signed deadlines.
  - Matched shard allocation, with debt booked on shard 0.
  - Fences only at chain ends.
  - Lowering a cap returns the old allowance first.
  - Recovery prefers the gateway's intent when no terminal was archived.
  - Retirement waits for a terminal per authorization.
  - Entry is a front-door phase with no backfill: unkeyed requests are fast at
    once, and keyed requests after the retention period.
  - Replays answer as today.
  - Rotation copies claims with their original time, and returns the old
    cluster's funds before granting. The gate closes against its own sink.
  - Rollups read the archive writer's balance view.

  TigerBeetle's state machine confirms that `exists` ends a linked chain;
  §4.2 now relies on that rather than leaving it open.
- **v7.** Codex (6 P1, 2 P2) and Fable (1 P1, 5 P2, 7 P3) found these problems
  in v6:
  - refunded holds could refill a lowered key cap;
  - a heartbeat's renewal was checked at arrival but ordered at publication,
    and the reaper relied on a monitoring metric sampled once a minute;
  - the node and the reaper applied different acceptance rules;
  - a fixed entry wait missed reservations still settling;
  - rotation dropped synchronous ownership too early, admitted in two clusters
    at once, and left a funding gap;
  - recovery could charge a refunded request;
  - late terminals after retirement could book twice;
  - replays needed the raw nonce;
  - expiry events and old claims had no rule;
  - funded workspaces got 402 while their funds sat in escrow.

  v7 answers them:
  - Capped keys stay synchronous, and the key ledger is gone.
  - The reaper acts only after a probe published under the authorization's
    ordering key comes back, and takes deadlines from every signed heartbeat.
    A heartbeat is `accepted` only if its publish was acknowledged before its
    deadline.
  - Entry waits on a scan of Python's idempotency index.
  - Rotation publishes the new cluster only after the old one is closed,
    carries synchronous claims while Python holds their scopes, and pre-funds
    the new cluster.
  - Recovery books the cheapest logged terminal.
  - Retired clusters answer `already_terminal`.
  - Replays rebuild the envelope only for the same nonce.
  - `two_phase_expired` always ends a chain, and claims expire with today's
    retention.
  - Python answers 503, not 402, while funds sit in escrow.
- **v8 changes direction.** Joseph chose regional leases on 2026-10-02, after
  seven rounds on a per-request ledger and a survey of how high-volume billers
  enforce spend.
  - **What carries over:**
    - the settle log written before acknowledgement;
    - the reaper and Decision 70;
    - matched shard allocation;
    - keyed and capped-key requests on the synchronous path;
    - the front door and the routing snapshot.
  - **What goes:** the TigerBeetle ledger, cluster rotation, scope and terminal
    claims, and fences on the change stream.
  - **What is new:**
    - owner-held leases, with cumulative conditional checkpoints;
    - workspace shards for the hottest workspaces;
    - the lease auditor, which checks live leases and closes dead owners'
      leases from the settle log.
- **v9.** Codex (7 P1, 4 P2, 1 P3) and Fable (2 P1, 5 P2, 7 P3) found these
  problems in v8:
  - closing an expired lease released money that live holds still needed, and
    a slow owner could keep admitting after the close;
  - Pub/Sub orders messages only within a key, so the auditor could book from
    an incomplete log and subtract its way to negative usage;
  - the owner, a node publishing for an unreachable owner, and the auditor
    could each decide a different terminal, and the auditor's reaps were not
    in the log;
  - the auditor could reap a renewed stream whose heartbeat sat in its
    backlog;
  - adding a key cap ignored the key's open fast holds;
  - pause exposure was stated as `remaining`, which refunds refill;
  - a negative shard beside a positive one let Python spend money the
    workspace no longer had;
  - the auditor had no durable commit protocol;
  - trust caps were per lease;
  - the identity omitted synchronous holds;
  - returns no longer repaid debt;
  - the hottest workspace's fallback repeated the pilot's grant storm;
  - a regional Pub/Sub outage could strand leases that the design said
    another region would close.

  v9 answers them:
  - One ordering key per lease. While a lease is open, its owner is the only
    publisher of its records, so the owner's decisions and the log's order
    agree.
  - An owner admits and decides only before its cutoff. The auditor drains a
    lease only after its expiry plus the skew, and keeps its reservation
    until every hold it could have admitted has ended.
  - The auditor is the only writer of consumption. Its commits are
    conditional on a stored log position, and they store the winners. It
    reaps draining leases at ticks in the log.
  - Keys move to the synchronous path behind a version fence, after their
    fast holds are booked.
  - Pause exposure is the sum of `L − consumed`, and the trust allowance is
    per workspace.
  - Shards never mix signs. Returns repay debt first, through the release
    primitive.
  - One identity covers leases and synchronous holds.
  - Sharded workspaces never fall back to the synchronous path.
  - A region's leases stay reserved while its Pub/Sub is down.
- **v10.** Codex (4 P1, 4 P2) and Fable (2 P1, 5 P2, 8 P3) found these
  problems in v9:
  - the auditor's knowledge of open streams lived only in a member's memory,
    so a member change could release a stream that ran;
  - heartbeats on a draining lease were renewed without today's validity
    rules;
  - an overrun made a lease's unbooked amount negative, which inflated the
    allowance and asked the release primitive to release a negative amount;
  - a draining lease could close at a wall-clock horizon before the auditor
    had applied a settle published before it;
  - records could expire unread during a long regional outage;
  - a record ID is not a cursor, publishes could fail ambiguously, and
    winners could be deleted before their request records were written;
  - federated settlement and other writers could leave a negative shard
    without the marker;
  - stopped leases held their unused remainder against the allowance;
  - the 1 MBps per-key limit was not computed;
  - the enclave has no durable settle outbox;
  - load-balancer draining stops at one hour.

  v10 answers them:
  - The auditor's per-lease commit stores open holds with their snapshots and
    deadlines, winners with their pending work, and its progress. It is
    conditional on that progress.
  - Owner records carry sequence numbers assigned when the publish is
    issued. Failed publishes are republished with the same numbers.
  - A draining lease's heartbeats are refused. Owners retire through deploys
    without draining.
  - Consumption and remaining allocation are separate. Releases, the identity
    and the allowance use the remaining allocation.
  - A lease closes only after the auditor applies a tick published after its
    drain ended.
  - Leases with unread or missing records stay reserved for an operator, and
    an archive subscription keeps every record.
  - A negative shard is covered at once from the other shards, or marks every
    shard in debt. Every writer is listed.
  - Stopping leases return their unused remainder.
  - Money records are about 250 bytes, the full records go to an unordered
    topic, and K is about 25 to 30 for the hottest workspace.
  - The loss without an enclave outbox is stated.
  - Gateways retire in an application-aware way.
- **v11.** Codex (4 P1, 4 P2) and Fable (1 P1, 5 P2, 6 P3) found these
  problems in v10:
  - the commit condition did not cover batches of front-door records, so two
    members could book the same terminals;
  - returns released allocation without lowering it, so a later release could
    take another lease's reservation;
  - draining leases' unknown holds dropped out of the allowance;
  - a hand-off had no completeness marker;
  - money arriving in a marked workspace never cleared the mark;
  - covering a negative shard in the settle path broke the stated lock order;
  - deploys need old owners kept for up to 2 h 20 min;
  - the enclave contract for a refused heartbeat was not stated;
  - the auditor's state was unsized;
  - a settle could reach the log before its full record, and reaps had no
    record inputs;
  - the archive loses the order between publishers;
  - a failed health check does not stop requests on existing connections.

  v11 answers them:
  - A commit version every commit advances, with winners inserted in the
    same transaction as their bookings.
  - Allocation per donor, lowered by returns.
  - Draining leases count their remaining allocation until an applied final
    checkpoint or a complete hand-off lists their holds. Hand-offs end with a
    manifest.
  - Every way money comes in repays negative shards first and clears the
    mark. Covering follows the own row, then donors in ascending order, and
    stays rare when shard count follows balance.
  - Owner retirement is a hard deploy requirement, with a leaving state in
    the hash ring.
  - The enclave stops and settles on any refused heartbeat (`stage_d.go`), so
    refusing a draining lease's heartbeats needs no enclave change.
  - Takeover loads progress and open holds first. Winners are packed one row
    per lease per commit, and request records' Spanner cost is estimated.
  - Full records are acknowledged before money records, and a stream's first
    heartbeat publishes its authorization record.
  - An archive rebuild uses an order-free rule for other publishers'
    terminals.
  - Gateways get an application retirement phase, a quill-cloud-proxy change.
- **v12.** Codex (1 P1, 1 P2) and Fable (1 P1, 3 P2, 7 P3) found these
  problems in v11:
  - the archive rebuild's order-free rule could change who won: it could
    charge a refunded request, or re-decide a stored winner;
  - staged full records could expire before a late auditor joined them;
  - the enclave contract was asserted without evidence, and `retry` was
    undefined;
  - nothing made shard count follow balance, so covering would run on
    routine overruns;
  - a stream's first heartbeat serialized two publishes;
  - and, among the P3s, the inflow writers, winner deduplication,
    connection close at scale-in, the price basis, donor order, staging
    lookups and the deploy-time allowance.

  v12 answers them:
  - A draining lease's terminals and reaps go to a per-lease drain log in
    Spanner. Its order follows the owner's sequence numbers, so a lease has
    one order, and a rebuild reproduces the live outcome.
  - Staged records are removed only once their winners' records are written,
    or their lease has closed without needing them.
  - The enclave's handling is cited at quill-cloud-proxy `a06050f`, and
    `retry` is defined.
  - A shard count that follows balance is a decision for Joseph before
    covering ships.
  - The authorization record and the first heartbeat publish together.
  - The P3s are answered in place.
- **v13.** Codex (2 P1, 1 P2, 1 P3) and Fable (1 P1, 2 P2, 7 P3) found these
  problems in v12:
  - an owner publish that timed out could still be stored after the drain's
    tick, and a rebuild would then let it beat the reap that won live;
  - a close was not fenced against a drain-log append committed after the
    auditor's last read;
  - the drain log's per-lease counter row would serialize a crashed owner's
    settles, and the enclave's retries of about 30 s would drop the tail;
  - settles between an owner's death and its lease draining depended on
    those retries;
  - a Spanner stall longer than the expiry window cuts streams fleet-wide,
    which was not stated;
  - concurrent first-heartbeat publishes could leave a reap without its
    record;
  - the enclave retries heartbeats three times on 502, 503 and 504, which the
    doc misstated;
  - and, among the P3s, the fence on the auditor's clock, the append
    condition, drain-log deletion, Invariant 4's wording, the record topic's
    backstop and `retry`'s meaning.

  v13 answers them:
  - The auditor stores the owner frontier when the lease drains. Owner
    records above it lose, live and in a rebuild.
  - The close transaction re-reads the drain log, and appends check that the
    lease is not closed.
  - The drain log is ordered by commit timestamp, with no counter row.
  - A front door that cannot reach an owner appends a terminal at once,
    whatever the lease's state. The owner's reaper adopts a terminal it finds
    there.
  - The Spanner-stall case is stated, and the expiry window is sized against
    Spanner's commit-stall tail.
  - The first heartbeat record carries what a reap needs.
  - The enclave's retries are cited exactly, with the first-heartbeat
    exception.
- **v14.** Codex (1 P2, 1 P3) and Fable (2 P2, 7 P3) found no money defect in
  v13. Their findings:
  - a terminal appended while the owner was briefly unreachable was adopted
    only at the hold's reap time;
  - an owner past its cutoff had no defined answer for a terminal, so its
    settles could die in the enclave's retry queue;
  - a rebuild had no branch for a lease with no stored frontier;
  - the enclave's heartbeat attempts and settle retries were misstated;
  - and, among the P3s, partitioned front doors, the reaper-versus-append
    race, Invariant 3's wording, late heartbeats and checkpoints, the first
    heartbeat's hold, and auditing adoptions.

  v14 answers them:
  - The owner reads its drain log at every renewal and adopts what it finds,
    carrying the row's record ID. Front doors tell it best-effort.
  - An owner past its cutoff answers `past_cutoff`, and the front door
    appends at once.
  - A rebuild with no frontier waits for draining, applies the archive's
    owner prefix up to its first gap, and stores the frontier first.
  - The enclave's timings are cited exactly.
  - The P3s are answered in place.
- **v15.** Codex (1 P1) and Fable (1 P1, 1 P2, 6 P3) found these problems in
  v14:
  - the rebuild for a lease with no stored frontier froze a frontier from an
    archive that could lag, or miss a suffix still awaiting export, so an
    acknowledged settle could be ignored forever;
  - a stream whose first heartbeat failed kept its estimate for two hours,
    which here would also hold the trust allowance;
  - and, among the P3s, adoption reads inside the renewal's transaction,
    adoption outside the terminal path, `retry` for a closed lease, peer
    forwarding against the heartbeat's budget, an owner resuming after a late
    renewal, and the enclave's drain time after a crash.

  v15 answers them:
  - The frontier becomes a fence time F stored when the lease drains. Owner
    records Pub/Sub received after F are ignored, live and in a rebuild,
    since the archive keeps the publish time.
  - A rebuild waits until the archive subscription's oldest unacknowledged
    message is newer than F, which proves the archive complete through F.
  - A streaming hold with no accepted heartbeat is released uncharged after
    the first-heartbeat allowance.
  - The P3s are answered in place.
- **v16.** Codex (1 P1, 1 P2, 2 P3) and Fable (1 P2, 7 P3) found these
  problems in v15:
  - publish times follow servers' clocks, not the order Pub/Sub received the
    records in, so live processing (received before the tick) and a rebuild
    (published by F) could disagree about a late owner settle;
  - a 409 for a closed lease is retried by the enclave's queue;
  - the first-heartbeat allowance has to cover the provider's time to first
    byte, since the enclave heartbeats only then;
  - and, among the P3s, the tick's receipt time, the archive's format, the
    sampled completeness metric, F on owner-initiated drains, renewing owners
    during a rebuild, republish bounds, durable heartbeat acceptance, and
    concurrent first settles.

  v16 answers them:
  - The auditor stores an owner boundary S, in receipt order, before anything
    depends on it. Live processing and a rebuild both use S.
  - A rebuild sets S only when none was stored, after proving the archive
    complete through F.
  - A closed lease's terminal gets today's settle-after-reaper answer, which
    ends the enclave's retries.
  - The first-heartbeat allowance is per route, from measured first-byte
    latency, and a heartbeat at stream open is listed as an enclave change.
  - The P3s are answered in place.
- **v17.** Codex (1 P1, 1 P2) and Fable (2 P2, 5 P3) found these problems in
  v16:
  - streaming `/v1/messages` was in the first cohort, but the enclave never
    heartbeats it, so releasing a hold before its first heartbeat would free
    a running stream;
  - a closed lease answered `settled` false even when the authorization's
    settle had won, so the enclave would log a charged settle as lost;
  - a per-route first-byte allowance would turn the provider's slow tail and
    its incidents into refused streams after long, already-paid waits;
  - a rebuild still proved completeness through F, by publish times, rather
    than through a tick in the order Pub/Sub received the records;
  - and, among the P3s, which commit stores S, writing S only once, routes
    with no measured first byte, and F's remaining uses.

  v17 answers them:
  - The fast path admits only streams the enclave heartbeats, by today's
    Stage D rule. Streaming Messages stays on the Python path.
  - A closed lease answers from the stored winner, field for field, as
    `_already_settled_gateway_data` does today.
  - Releasing a stream's hold before its first heartbeat waits for the
    enclave to heartbeat at stream open. Until then streaming holds keep
    today's 2 hours, and no per-route allowance is needed.
  - A rebuild proves the archive complete through a fence tick: the one
    stored with S, or its own.
  - S is written once, in the commit that advances progress to it, and F's
    one use is named where F is defined.
  - The P3s are answered in place.
- **v18.** Codex (1 P2) and Fable (2 P2, 4 P3) found no money defect in v17.
  Their findings:
  - a closed lease answered "released uncharged" for an authorization whose
    winner had already been deleted, so a late retry of a charged settle
    would be logged as lost;
  - "streams the enclave heartbeats" was asserted by route, while the enclave
    heartbeats only when the answer carries the `stage_d` payload and it
    booted with heartbeats on;
  - a rebuild's S could include owner records received after its tick, so it
    was not the receipt-order boundary the live path keeps;
  - and, among the P3s, the settle queue's capacity, lookups for drain-log
    and closed-lease winners, an owner admitting while its publishes fail,
    and what T is.

  v18 answers them:
  - A closed lease answers from the stored winner while it is kept, then from
    the written records, and as released uncharged only when neither has a
    winner. Winners are deleted only after their records are written.
  - The owner applies today's Stage D rule with its inputs: the kill
    switches, the pilot set and the verified Stage D boot, which an enclave
    registers only when it heartbeats. The envelope carries the same
    `stage_d` payload. The release before a first heartbeat applies only to
    boots that declare the stream-open heartbeat.
  - Whoever stores S, the auditor or a rebuild, stores it in the commit that
    books every record up to it. So a record at or below S that arrives later
    is a duplicate, and one above S is ignored, live and in a rebuild alike.
  - The P3s are answered in place.
- **v19.** Codex (2 P2) and Fable (1 P2, 5 P3) found no money defect in v18.
  Their findings:
  - a verified boot does not prove the enclave heartbeats: a boot in the
    spend-lease shadow mode registers without heartbeats on, and the Stage D
    signer falls back to its key;
  - once a lease's winners are deleted, a refund has no record to answer a
    lookup from, and a miss in the records was answered "released";
  - and, among the P3s, refunds after deletion, the lookup key, the kill
    switches' effect on running streams, the auditor's share of the early
    release, and what an owner whose publishes fail still does.

  v19 answers them:
  - Fast streaming admission requires a boot whose registration declares
    that it heartbeats, an enclave change; until it ships, streams stay on
    Python.
  - Winners are kept at least 7 days after close, beyond the enclave's
    queue. Before deletion every winner has a written record: generation
    and activity records when charged, a compact disposition record with its
    boot binding for a refund or a release. A miss answers `pending`, as
    today's helper does, never released.
  - A is minted with its lease in it, so a lookup by A finds the lease.
  - The early release is the owner's alone.
  - The P3s are answered in place.
- **v20.** Fable (1 P2, 5 P3) found no money defect in v19. Codex's round 19
  stalled before its verdict; its notes pointed at the same place as the
  last point below. The findings:
  - the heartbeat declaration had nowhere to live: `GatewayBoot` and the
    registration route carry no capability, so either every stream stayed on
    Python with no way to tell when that ended, or an absent field was read
    as declared;
  - and, among the P3s, leases an operator closed, the outcome value for a
    release, the column the row-deletion policy reads, A's shape, and the
    pilot's first cohort.
  - From Codex's notes: a disposition record written once to ClickHouse
    could not be rebuilt after its pack was deleted.

  v20 answers them:
  - The declarations, heartbeats and the heartbeat at stream open, are
    stored on `GatewayBoot` from the registration route, a standalone Python
    change in §8; a missing one means undeclared. Python's own rule reads the
    same field once every accepted image sends it.
  - The auditor publishes every winner's outcome to the record topic before
    its pending work is done, so the Cloud Storage export can rebuild any
    lost record.
  - The P3s are answered in place, and the enclave's lookup is described as
    it is: after a settle times out, counting a loss only for
    `reaped_snapshot`.
- **v21.** Fable accepted v20 (no money defect, 5 P3). Codex (1 P2) found
  that the archived outcome could not say which of two archived full records
  won: an enclave's retry carries a compacted record with a different digest,
  and both are archived. It also noted that re-registration must replace the
  declarations as sent, which today's `observe_gateway_boot` merge does not.

  v21 answers them:
  - The archived outcome carries the winning terminal's full-record digest.
  - A re-registration replaces the declarations; Python's own rule reads them
    behind a setting turned on once every accepted image declares, and the
    enclave computes the declaration on both registration paths.
  - Fable's P3s: the record topic's `kind` attribute and duplicate outcomes,
    who rebuilds a lost record, the columns A must fit, and the lost-charge
    log a `pending` answer causes.
- **v22.** Fable accepted v21 (no money defect, 3 P3). Codex (1 P2) found
  that a reap had no full record in the record topic, so a reap's lost records
  could not be rebuilt from the export after its pack was deleted.

  v22 answers them:
  - The auditor publishes a full record for each reap, built from the first
    heartbeat record and the reaped snapshot, before the outcome that names
    its digest.
  - The live join from a winner to its staged record is by authorization and
    digest, as the rebuild is.
  - A boot registers, and re-registers, through one path, so its declaration
    changes only with a new boot.
- **v23.** Codex accepted v22 (no findings). Fable (1 P1, 1 P3) found that
  reaps were priced without the fee layer today's reaper applies: a heartbeat
  record carried usage and prices but not the receipt fee or the app markup,
  so the auditor's reap undercharged by them, and an owner's reap, priced with
  the envelope's fees, would disagree with the auditor's sum at the next
  checkpoint and revoke a healthy lease.

  v23 answers them:
  - The owner prices each heartbeat once, through the same fee layers as a
    settle, and every accepted heartbeat record carries that running charge,
    as today's heartbeat answer carries `running_micro`. A reap charges the
    last accepted heartbeat's running charge.
  - Every terminal record carries its money fields; the auditor books a
    record's amount and never prices one itself.
  - A reap's full record carries the fee terms and names the heartbeat record
    it was built from.
- **v24.** Codex and Fable both accepted v23 with no defect. Their closing
  notes: the owner's terminal arithmetic named only settles and refunds
  (Fable), and the checkpoint audit proves accounting, not pricing (Codex).

  v24 answers them:
  - A reap moves its estimate out of `held` and the last accepted running
    charge into `consumed`; a release moves it out and books nothing.
  - The pricing limitation is stated, with its two checks: the shadow
    comparator before cutover, and a sampled repricing job after it.
- **v25.** Codex (1 P2) found that v24's "each charge is still capped at its
  hold" contradicted settle overruns, which are booked in full. v25 scopes the
  cap to heartbeat running charges and the reaps that use them.
- **v26.** Joseph approved v25 on 2026-10-03. v26 checks the design against
  the work in flight on the same path and adds §4.13. What the check changed:
  - a workspace on the fast path gets no speculation grants, so its unsettled
    exposure has one bound;
  - the 503-instead-of-402 change covers the insufficient-credit precheck
    (#1461), whose answer the enclave caches;
  - at quill-cloud-proxy `29be0fdd` a third registration path exists
    (speculation shadow), which the declaration rule covers;
  - deleted keys keep their `tr_key_limit` rows, so the auditor can book their
    usage;
  - the shadow comparator also checks the answer bytes the enclave decodes;
  - §8's first measurement is recorded: 2.3 commits per generation.
- **v27.** Joseph asked for TLA+ in the plan; §5.1 names the five specs, the
  rules they follow and what model checking does and does not prove, and §8
  puts them before the spike. Fable (1 P2, 5 P3) reviewed v26:
  - "handled as `_release_key_or_skip_deleted` handles it today" was wrong
    for the auditor: for an uncapped key with no row that helper raises,
    which would stall a whole lease's commit;
  - and, among the P3s, whether the speculation rule is per workspace, its
    transitions, the fact the issuer must read, the backoff's real scope, and
    which answer bytes are frozen.

  v27 answers them:
  - The auditor books a key's usage to its recorded shard, else shard 0,
    creating the row if the key has none, so a missing row never fails the
    lease's commit.
  - The speculation rule is per workspace, with "on the fast path" defined
    for the issuer and both switches ordered so the bounds never overlap.
  - The P3s are answered in place.
- **v28.** Codex (1 P1, 1 P3) reviewed v26, and Fable (4 P2, 7 P3) reviewed
  v27's TLA+ plan. Their findings:
  - stopping new speculation grants cancels nothing already issued, so the
    workspace could carry both bounds: the switch between modes was not
    serialized and did not count outstanding rights (Codex P1; it binds only
    once speculation dispatches);
  - the release before a first heartbeat had no spec;
  - the takeover hazard was modeled in `AuditorCommit` while its invariant
    lived in `TerminalOrder`;
  - "the mutants run in CI" had no mechanism, and `proofs/check.sh` fails on
    any counterexample;
  - the executable shadow the plan cited was deleted with the pilot, while
    its spec kept running;
  - and, among the P3s, what model checking does not replace, the third
    assumption, which spec owns two half-invariants, lock order, the switch,
    and how traces are checked.

  v28 answers them:
  - The switch is serialized with both issuers, and what the speculation
    issuer still records is subtracted from the lease allowance.
  - §5.1's table assigns the release and the takeover property; mutants get a
    runner that requires the named invariant's violation; a manifest names
    each shadow and CI fails if one is missing; `RegionalQuotaLease` is
    retired when `LeaseLifecycle` lands.
  - §5.1 states what the specs do not cover.
  - The enclave's 32,000-token default output cap (#440) is recorded as
    widening overruns.
- **v29.** Fable (2 P2, 4 P3) reviewed v28:
  - the 32,000-token ceiling was recorded as something to size against, but
    a request that does not stream can settle at about sixty times its
    512-token hold, which would take settled spend past the trust allowance;
  - §8 built the debt mark before modeling it;
  - and, among the P3s, the cache-age mutant, where the shadows live, what
    lowers the issuer's exposure, and a request that carries a descriptor.

  v29 answers them:
  - A stream is cut at its hold today, so it cannot outrun it. Requests that
    do not stream and name no output limit stay synchronous until their hold
    is priced at the ceiling the enclave sends.
  - Modeling is step 3, before any code for a modeled protocol; the debt
    mark waits for `CreditDebt`.
  - The Go service lives in this repository; `CreditDebt` and `KeyCapFence`
    are shadowed in Python; a spec written before its code names its shadow
    as pending.
  - The P3s are answered in place.
- **v30.** Codex (3 P2) reviewed v28 and found the serialized switch closes
  its round-26 P1. Its findings were in the TLA+ plan:
  - `AuditorCommit`'s takeover property read "settled, or reaped at that
    snapshot", which a winning refund would violate;
  - nothing assigned to `CreditDebt` would detect a workspace that repaid its
    debt and stayed marked;
  - a spec could not both precede its code and require a shadow that drives
    that code.

  v30 answers them:
  - The takeover property keeps the winning terminal, refunds included, and
    requires the snapshot reap only when no other terminal won.
  - `CreditDebt` checks that repayment clears the mark, with a mutant that
    leaves it set.
  - The manifest names each spec's implementing paths; the shadow may be
    pending only while none of them exists.
- **v31.** Codex (3 P1) and Fable (1 P2, 3 P3) reviewed v30, and the first
  spec was written. Their findings:
  - a caller's output limit can still become a larger limit at the provider:
    with a thinking budget the enclave sends the budget plus the limit, so a
    hold priced at 100 tokens can settle at 8,292 (Codex P1);
  - the stream cap does not bound the charge: the enclave's meter counts the
    bytes it relays, and the settle bills the provider's count, which
    includes reasoning that was never relayed (Codex P1);
  - a cache write bills 1.25 times the input rate, above a hold priced at
    the input rate (Codex P1);
  - "pending while none of the implementing paths exists" could not hold for
    `CreditDebt` and `KeyCapFence`, whose surrounding code exists (Fable P2);
  - and, among the P3s, which regions cut a stream at its cap, the test for
    "names no output limit", and requests that carry a descriptor.

  v31 answers them:
  - v29's "a stream cannot outrun its hold" was wrong and is withdrawn.
    §4.13 lists the three ways a settle passes its hold. The fast path takes
    only requests whose hold covers what the provider can bill: a caller
    limit, no reasoning, and input priced at the cache-write rate (§4.11).
    Shadow measures the rest before the pilot (§8), and the enclave stating
    its ceiling in authorize widens the cohort (§9).
  - The manifest gives each spec a state. A planned spec names where its code
    will go and fails once that exists; `CreditDebt` and `KeyCapFence` each
    name a new pure module.

  Writing `TerminalOrder` changed the plan in four places:
  - Invariant 5 is not its to check. With no amounts in the model, "a settle
    wins only for a stream that ran" restated a guard. The reap half moves to
    `AuditorCommit`, and the signature half is no spec's.
  - It gained a property with a counterexample behind it: a lease never
    closes over a stream whose first heartbeat was answered. A tick published
    before the publish deadline breaks it.
  - The owner's cutoff is modeled as what makes the fence deadline cover its
    publishes, so an owner that issues after its cutoff breaks Invariant 4.
  - It models a request that does not stream beside a stream, since those go
    first. What keeps a lease from closing over a running request the
    auditor cannot see is the drain's end condition, which is
    `LeaseLifecycle`'s.

  Looking for a mutant that would break "a settle wins only for a stream
  that ran" is what showed that it restated a guard. The rule that every
  invariant and property needs such a mutant came from that.
- **v32.** Codex (3 P1, 1 P2) and Fable (3 P2, 5 P3) reviewed v31, and Codex
  reviewed the first spec (#1515). On v31:
  - three more ways a settle passes a hold that the two conditions did not
    see: image-capable Gemini models are sent no ceiling, Fugu bills
    orchestration tokens beside the caller's limit, and one endpoint's
    cache-read rate is above its input rate (Codex P1s);
  - the measured gate could not fail: its tolerance was to be fitted to the
    data it gated, and an endpoint never measured was admitted (Fable P2,
    Codex P2);
  - the cohort had become narrow by the shape of a request, while §6 and the
    rest still assumed the hottest workspace's whole rate on the fast path
    (Fable P2);
  - three planned specs naming one directory could not become implemented
    one at a time (Fable P2).

  v32 answers them by going back to the cohort Joseph approved in v25:
  - The narrowing of v29 to v31 is withdrawn. Making a hold cover the bill
    needs every endpoint's billing behaviour to be known, the reviews found
    exceptions faster than conditions could be written, and pricing a hold
    at its ceiling would reserve about sixty times what a request spends.
  - §4.13 keeps every mechanism the reviews found, and says what bounds an
    overrun instead: it is the hold and the settle of today's path, it stops
    admission under its lease at once, it is booked within seconds, debt
    stops fast admission within the state cache's age, and leases are for
    trust tiers that allow them. Invariant 9 and the overrun window say so.
  - Whether holds should cover the bill is a pricing decision for both
    paths, now in §9 as Joseph's call.
  - Each planned spec names its own package.

  From the spec's review:
  - The release before a first heartbeat must ask for no heartbeat issued.
    "None accepted", read as none acknowledged or none stored yet, releases a
    hold whose heartbeat then lands. §4.5 now says so.
  - `TerminalOrder` gained the adoption property: adopting any drain row but
    the first passed every claim before.
- **v33.** Codex (2 P1, 4 P2) and Fable (2 P2, 7 P3) reviewed v32. v32's
  argument was that the hold and the settle are today's, so the fast path
  adds no exposure. The amounts are today's. The conclusion was wrong:
  - today an overrun that empties the balance refuses the next request,
    because settle and authorize meet on one row. On the fast path other
    leases, capacity that refunds free, and top-ups already in flight keep
    admitting until the overrun is booked and the debt mark reaches every
    owner. Codex's sequence spends $300 where today's path spends $120;
  - the allowance did not bound the requests in flight. An overrun is booked
    against the allocation first, so a lease whose allocation was used up
    counted as no exposure while its other holds were still open, and new
    leases were granted beside them (Fable: about 9,400 requests in flight
    where the text implied 2,500);
  - "the trust tier that allows leases" was not defined, nothing enforces a
    tier today, and tier 1 is one payment that a stolen card also makes;
  - an overrun stops its lease only when it exceeds the lease's spare
    capacity; the exposure sum netted one lease's deficit against another's
    capacity; a return could be negative; "its provider's ceiling less its
    estimate" bounds nothing where a provider bills outside the ceiling;
  - a hold whose first heartbeat was issued and never stored was stranded
    for as long as its owner kept renewing.

  v33 answers them:
  - A grant counts, for each lease, the larger of its remaining allocation
    and its open holds, never below zero and never netted. So the holds in
    flight stay within the allowance, which is what bounds the window: an
    allowance's worth of holds, each overrunning by what its provider bills.
    §4.13 says what differs from today (when an overrun is seen) and what
    does not (the amounts, and the total a balance buys).
  - Leases are for tier 3 at first, with a fresh reconciliation, enforced in
    the grant before the pilot widens. Allowances are sized as allowance
    times the largest ratio the tier can route to.
  - Returns are never negative. An owner that cannot publish for a lease
    stops renewing it. The debt mark can be set on a solvent workspace whose
    balance is mostly leased; it heals, and a floor of headroom outside
    leases keeps that rare.

  `LeaseLifecycle` was written between the two versions. It has one lease
  and no money. Grants, the allowance, returns and a settle above its hold
  moved to `CreditDebt`, and the reviews of `TerminalOrder` (#1515) showed
  it needs the fence tick after the publish deadline, not the draining mark
  after the cutoff.
- **v34.** Codex (3 P1, 2 P2) and Fable (3 P2, 7 P3) reviewed v33. v33 had a
  grant count each lease's open holds from its last checkpoint, and argued
  that the allowance bounded the window however late an overrun was booked.
  Their findings:
  - the overrun and the checkpoint that carried the open holds were two
    records, applied in two commits. Between them the lease counted as
    nothing, and so did a lease whose owner died before its next checkpoint,
    once the drain log's settles had used its reservation up (Codex P1s,
    Fable P2);
  - an overrun was still visible to Spanner only when the auditor booked
    it. Until then other leases could be replaced round after round against
    headroom that was already spent ($960 in Codex's sequence), and Python
    admitted the same workspace's synchronous requests against it (Fable:
    15,000 holds on a ten-minute lag);
  - holds that end below their estimate free room, so the estimates admitted
    in the window are not bounded by the allowance, only the charges are;
  - the allowance was said to bound a workspace's holds, where it bounds
    its lease holds;
  - the stored tier is the effective one, so an operator's override reaches
    it without the payment history §4.11 listed, and a dispute's latch
    lowers it before the stored number changes;
  - refusing a grant on the reconciliation's age would stop every grant in
    the fleet when one customer's webhook is retried for half an hour;
  - stopping renewals when publishes fail can cut a stream that was waiting
    for its first byte when they recover.

  v34 answers the first three with one rule in §4.2: a shortfall is reserved
  when it is known. A terminal its lease has no room for raises the lease's
  allocation in Spanner at once: by its owner, by the front door that
  appends it to the drain log, and by the auditor behind them. So a lease's
  remaining allocation is never less than its open holds, the exposure a
  grant counts is v25's again, and headroom never counts spent money for
  longer than one write. The window the fast path adds is the state cache's
  maximum age, for other owners, once an overrun means debt.
  - §4.13 distinguishes the holds open at once, the estimates admitted and
    the charges, and says the allowance is about leases.
  - §4.11 reads the effective tier with its latch, allows the override on
    purpose, and does not refuse on the reconciliation's age, which §9 now
    lists as open.
  - §4.2 says what the publish-failure rule costs, and §5.1 that no spec
    shows an owner reaches its cutoff.
- **v35.** Codex (2 P1, 2 P2) and Fable (3 P2, 7 P3) reviewed v34. Neither
  could take a lease's remaining allocation below its open holds. Their
  findings were about the other claim, that headroom does not count spent
  money, and about what the rule costs:
  - the owner's write was conditional on the lease being open, so after a
    Spanner stall longer than the expiry window it failed against a lease
    already marked draining, and the shortfall waited for the auditor;
  - a front door reserved only in its append, which waits for the full
    record's publish;
  - three writers now change one lease's allocation, and the auditor stored
    a figure computed from an earlier read under a version the other two do
    not advance;
  - a lease admits down to its last hold, and returns its spare when it
    stops, so that every ordinary overrun after that is a shortfall write:
    the low-water mark kept no room, and "commits do not grow with requests"
    was no longer true as written;
  - a dispute the reconciler never saw leaves a workspace its tier with no
    time limit, and nothing required that to be settled before widening.

  v35 answers them:
  - The owner's write is conditional on the lease not being closed, comes
    before the publish, and is retried past the cutoff. A settle is never
    held for it when Spanner does not answer. That leaves one case that
    waits for the auditor, and §4.13 names it.
  - A front door reserves first, in a write keyed by the record.
  - Every writer changes the allocation by arithmetic in its own
    transaction, and a raise does not advance the commit version.
    `AuditorCommit` models a raise between a member's read and its commit.
  - A lease keeps an overrun reserve: admission stops short of it, and a
    return leaves it for the holds still open. One shortfall write is in
    flight per lease. §6 gives the rate expected and the benchmark measures
    it.
  - The auditor checks the shortfall an owner reports against the open holds
    in its checkpoints.
  - Widening waits for the stale-reconciliation policy.
- **v36.** Codex (2 P1, 1 P2, 1 P3) and Fable (3 P2, 4 P3) reviewed v35.
  Every finding was about a mechanism v35 had added to make "one write"
  true everywhere:
  - the owner waited for its write before publishing, which either held the
    lease's later records behind a Spanner commit, a cross-Atlantic one from
    Europe, or let them pass the terminal and fail the checkpoint audit; the
    deadline had no size;
  - the front door's separate reservation had no condition on the lease's
    state, so one that landed after close was never released, and nothing
    owned its retry when it failed;
  - the reserve made a return negative once overruns had used it, and the
    low-water mark and the top-up's size ignored it;
  - one write in flight bounds how many there are at once, not how often
    they happen;
  - §4.13 and §5 still said Spanner saw an overrun as soon as an owner did.

  v36 removes the mechanisms and states what is left:
  - The auditor's raise, in the commit that books a record, is what keeps a
    lease's remaining allocation at or above its open holds. That holds
    before the record is applied too, because an unbooked terminal's charge
    is still inside the stored allocation. It never depended on the owner's
    write.
  - The owner's write only brings an overrun to Spanner's headroom sooner.
    It is not awaited, so no record waits and the log's order is untouched.
    When it is lost, the auditor's booking does it, and §4.13 and §5 say so.
  - A front door raises inside its append again: one transaction, under the
    append's own condition, retried by the gateway as a failed settle is
    today. The record's publish before it is a stated wait, with a deadline.
  - The reserve is a buffer, defined once, read by admission, the low-water
    mark, a top-up's size and a return, and stated to be for load and not
    for safety.
  - §6 and Target 2 say commits grow with the overruns a buffer does not
    cover.

  v36 also checks the design against what merged on 2026-10-04 (§4.13): the
  hold-time batch in authorize (#1516), billing at the authorization's
  prices (#1521 and the enclave's #459), the receipt-key fix (#1524) and key
  management (#1496).
- **v37.** Codex (2 P2, 2 P3) and Fable (1 P2, 6 P3) reviewed v36. Neither
  broke the identity, conservation through close, or the buffer's rules.
  What they found:
  - one corner of the identity: an owner that reaps two silent streams,
    admits against the room they freed and dies before the reap records
    are stored leaves the streams' settles to arrive through the drain log
    at full price, and the lease books more than its allocation;
  - "within one write" is two when a write for the lease is already in
    flight;
  - the tier a provider reports at settle is a pricing input the envelope
    does not carry, for requests that name the priority or auto tier;
  - Python's requests outside #1521's predicate are not priced "live": the
    tariff schedule is read as of the authorization, so only a replaced
    catalog entry differs. Pricing those requests from the envelope extends
    Joseph's decision and was presented as following it;
  - today a declined booking leaves a durable intent, and does not wait in
    the gateway's queue;
  - `recorded` had no wire shape;
  - #1516's three operations are the path where the first shard has room;
  - the buffer was missing from §9's allowance sizing, was keyed by
    endpoint where a request's shape predicts an overrun, and was kept by
    holds that may never run.

  v37:
  - Room a terminal frees is let again only once its publish is
    acknowledged (§4.2), and `CreditDebt` gets an owner that dies in
    between and a mutant for the rule.
  - The windows say one write or two, and the comparison with today is with
    a durable intent.
  - Requests that name the priority or auto tier stay synchronous.
  - §4.13 states what Python's other requests are priced from, and §9 lists
    the price basis of the fast path's as Joseph's call.
  - `recorded` is today's `intent_durable` answer on the wire.
  - The buffer is stated in §9's sizing, keyed by request shape too, and
    counts a stream from its first heartbeat.
- **v38.** Fable accepted v37, with five P3s. Codex (1 P1, 2 P2, 1 P3) did
  not:
  - `pending` kept freed room from admission, but a later terminal's
    overrun could still use it. With holds A, B and C of $10 under a $30
    lease, A reaped at $1 and unpublished, and B settled at $19 and
    published first, an owner that then died left $1 behind C's hold.
    Fable's proof of the rule had assumed that the log holds a prefix of
    the owner's decisions; the design had never said so, and assigned
    sequence numbers at publish, not at decision;
  - "its estimate less its charge" let an overrun add a negative amount to
    `pending`, which freed room;
  - Python reads its clock twice in authorize, so a tariff change between
    the readings prices the hold and the bill differently with no catalog
    entry replaced;
  - the 170 writes a second were presented as an estimate the overrun
    figures support, and they do not.

  v38:
  - A lease has one order (§4.2): deciding a terminal, numbering its record
    and moving the books are one step under the lease's lock, and records
    are published in that order. The log holds a prefix of the decisions,
    which `TerminalOrder` already modeled and `CreditDebt` now has a mutant
    for.
  - `pending` takes only what a terminal frees. The low-water mark puts it
    back, so a slow topic does not make every busy lease ask for another.
  - The first claim is stated in the log's sense.
  - The cohort is Python's `standard_endpoint_pricing`, which also keeps
    partner-billed routes out; a reported priority tier nobody asked for is
    billed at the envelope's price and alerted.
  - §4.5 says what answering `recorded` costs: no content broadcast and no
    generation ID in the response, as for a durable intent today.
  - One clock reading in authorize is a standalone Python change (§8).
  - §6 calls the 170 a projection.
- **v39.** Codex and Fable both accepted v38, with one and four P3s. No
  mechanism changes:
  - what else takes the lease's lock (an admission, a heartbeat's record, a
    checkpoint, a return), and where the step begins and ends: after the
    full record's publish, and with the record handed to the ordering key's
    queue, with no wait under the lock;
  - §4.5's "its memory follows log order" cites the lease's order;
  - §4.8's gap rule is named as the order's backstop, and `CreditDebt`'s
    auditor is said to apply whatever is stored;
  - the reaper race in §5 lasts as long as the lease's queue is held back,
    not always milliseconds.

  One correction came from writing `CreditDebt`. v38 called a hold open
  until a terminal for it was applied. The model refuted that at once: a
  refund that is stored and not yet booked frees room, the owner admits
  against it, and three holds have no applied terminal under a lease of
  two. The claim is about holds whose terminal the log does not hold, and
  §4.2 now says so.
- **v40.** Codex and Fable both accepted v39, with one and two P3s on its
  new sentences:
  - a stored, unbooked terminal's charge is inside the stored allocation
    only net of the shortfall its record carries, which is not stored until
    it is booked;
  - the claim's "log" includes a draining lease's drain log;
  - the order's backstop is the live gap rule, so the sentence moved there
    from the rebuild's check.
- **v41.** No mechanism changes. What landed after v40, and how it fits:
  - new workspaces start on one credit shard (#1529), the first part of
    step 4's shard-count item (§8);
  - a parked design takes one round trip out of the synchronous settle
    (#1530), with answers and records that must stay byte for byte the
    same, so nothing the comparator reads changes (§4.13);
  - Target 1 names where it is read: the enclave's `authorize_ms`, logged
    since quill-cloud-proxy #389 (§3). The enclave facts §4.13 cites were
    checked again at `c21dc893`, whose one change is that the request log
    reports a kept-alive connection's idle wait on its own, as
    `idle_wait_ms`, and leaves it out of `accept_to_start_ms` and the new
    `request_ms` (#394);
  - a workspace on one shard cannot have a negative shard beside a positive
    one, so three sentences about that state now say so (§4.7, §4.13, §9).

  Codex's review of the first draft (1 P2, 2 P3) corrected three of its
  sentences: `settle_ms` is not a settle's latency and no field is logged
  for every request; covering is proposed, not running; and the phase
  fields are #389's, not #394's. Fable's (1 P2, 6 P3) corrected more: a
  settle on the fast path waits for two publishes, or for a drain-log
  append, not for one publish; `authorize_ms` adds up calls, retries and
  waits, in whole milliseconds; sixteen shards was the default only from
  #703 to #1529; the two counts of a settle's operations count different
  things; and the status line said only what v26 to v41 added, not what
  they changed. Both then accepted, Fable with three P3s: the status line
  now lists every rule that changed after the approval, and the one-time
  pass is said to include a one-shard workspace's negative row.
- **v42.** Rules that writing `LeaseLifecycle` showed the design had left
  unsaid. The first version of the spec made a renewal and its answer one
  step, and Fable's review of it (#1533) found what that hid: an answer that
  arrives after the owner has marked its lease draining, applied by a
  handler that takes the lease up again, admits under a draining lease. So:
  - an owner process uses only the leases it was granted, and none it has
    let go; a request that names a lease it does not hold is answered as
    past its cutoff (§4.3, Invariant 6);
  - a process takes a new epoch each time it starts (§4.2);
  - a renewal's answer is applied only to a lease the owner still holds
    (§4.2);
  - a forced exit stops admitting before it cuts its chunks (§4.2);
  - the owner's draining write is conditional on the lease being open and
    on its epoch (§4.2);
  - Invariant 10 says what a replayed renewal does, where it said replays
    change nothing.

  §5.1 says what `LeaseLifecycle` can and cannot show of Invariants 6 and 7,
  and that a guard's survival is now a row in a table that CI checks.
- **v43.** No rule changes. Two documents that landed on 2026-10-06, and
  how they fit (§4.13):
  - async settle on the settle outbox (#1545) shortens the synchronous
    path's settle and leaves leased requests out. A drained settle commits
    five times where today's commits once, an async overrun reaches Spanner
    when the drain books it, and its `pending` is not the fast path's
    settled. Whether fast-path requests answer its settlement object is
    added to §9, and the comparator leaves its fields out and compares an
    async request by its booked outcome (§8);
  - the frozen billing snapshot (#1390) is a pricing contract the compiled
    service can share with Python and the enclave, for the cohort it
    covers. It refuses requests under leases, which concerns who settles,
    not the arithmetic.

  Also: Python's second clock reading is #1542 (§4.13), and §5.1 says what
  writing `CreditDebt` added: the larger-of write as a claim of its own,
  four configurations, and two assumptions.
- **v44.** One rule for §4.8, which writing `AuditorCommit` showed it
  needs: everything a member writes for a lease, its commit, a reap row,
  the close, a gap's stop and an audit's alert and revocation, is
  conditional on the commit version it read; the alert is raised with the
  commit that stores the checkpoint. Pub/Sub can give a lease back to a
  member whose memory another member's commit overtook. A reap from that
  memory would charge an older snapshot, a gap declared from it would stop
  the lease for a gap the log does not have, and an alert from it may be on
  a checkpoint above S. When the version refuses any of these writes, the member
  re-reads: it drops what it applied and has not committed, with its place
  in the records and the drain log, and applies again from a fresh load.
  Keeping its place would let it close with a drain-log row unbooked. With
  many leases in one transaction, a statement that matched no row is that
  lease's refusal, and the member acknowledges none of its records.

  The rule was found one write at a time: the reap while writing the spec,
  re-reading by Codex's review of v44, the gap and the alert by Codex's
  second and third reviews of the spec. It is stated once so the code
  guards every write the same way. A member also commits what it applied
  before it declares a gap, or a fault it found before the gap is never
  raised (Codex's fourth review of the spec).

  §5.1 says what `AuditorCommit` and `KeyCapFence` show, the claims Codex's
  reviews added to `CreditDebt`, and the two assumptions the new specs add.
- **v45.** W2b, the way back for a lease stopped at a gap, is smaller (§4.8).
  Before, a rebuild was a program of its own, with two cases by whether S was
  stored, a tick it published itself, and rules for deciding what a member
  decides. No lease with S stored needs one: `StopForGap` refuses it, and S is
  stored only with every owner record up to it applied. So a refill applies the
  archive's records, and a tick from the archive, by the member's own code. The
  gap keeps the others' commits, reaps and closes out until its last commit,
  which stores S and clears the gap together.

  Codex's reviews of the drafts found that a tick could come between the
  cleared gap and S; that a subscription which had dropped messages looks like
  one that had delivered them all; that the files' order says nothing about the
  records', so the reading needs a bound of its own (`granted_at`); and that
  the settle log's subscriptions kept messages for seven days where this
  document says 31. They keep them 31 days from v45 on. This document also said
  that a lease with unread records never closes. That holds while Pub/Sub keeps
  them, and for records that the auditor can decode.

  `AuditorCommit` gets the refill before the code is written: a member that
  applies the log's records by number and then a tick, and clears the gap with
  S. There S is at least the boundary that the first fence tick defines
  (`BoundaryIsS` has them equal today), and nothing decided before disagrees
  with it.
