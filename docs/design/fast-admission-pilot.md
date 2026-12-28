# The fast path's pilot: Joseph's workspace

The design's rollout step 8 (`fast-admission-and-batched-settlement.md`
§8), as `fast-admission-production-rollout.md` asks: what the pilot enables,
what it checks, and how it turns off. It starts on Joseph's own workspace,
on his word (2026-10-14), after P1's runs 1 to 6 (`fast-admission-p1-results.md`),
and adds one customer's workspace on his word (2026-10-16).

## Where the client lives

In production the enclaves call the control plane's internal routes,
`/internal/gateway/authorize`, `heartbeat`, `settle` and `refund`
(`routes/internal/gateway.py`), and the control plane reserves credit in one
Spanner transaction per request. The design has the enclave call the fast
path itself in the end; for the pilot the control plane calls it, for three
reasons found on 2026-10-14:

- the enclave's measured image accepts one billing authority,
  `https://trustedrouter.com` (`validateControlPlaneEndpoint` in
  quill-cloud-proxy), and a new address or variable is a new image;
- an AWS enclave reaches the control plane over vsock alone and cannot reach
  a GCP VPC address at all;
- the fast path's nodes are in GCP `us-central1`, where the control plane
  that serves that region runs on the same network.

So the pilot is the control plane in `us-central1` calling the front doors
(`fastpath/internal/frontdoor`, internal addresses, port 8080) for a
request in the cohort, and today's path everywhere else. The enclave is
unchanged.

## What it enables

For an authorize in the cohort, the control plane asks a front door (`POST
/v1/authorize` with the workspace, the authorization id as the request's
hash, the estimate, the stream flag and the enclave boot's binding) and,
if admitted, writes the authorization row with the sealed envelope in its
payload and reserves nothing: no credit hold, no key hold; the
`tr_reservation` row it writes holds nothing and carries only the
idempotency scope. The hold is the lease's. At settle or refund the
control plane prices the actual charge as today, forwards the terminal to
a front door (`/v1/settle` with the charge, the full record and the money
fields; `/v1/refund`), and then writes the terminal's records alone: the
authorization marked settled with its finalization facts, the generation
record, the activity row and the benchmark row. It claims no reservation,
releases no hold, books no credit usage and pays no markup; the lease
booked the usage, and the audit (`fastpathctl audit`) holds it. It books
the charge to the key's usage and window counters (`tr_key_limit`), as
today's settle does for a key that held nothing, so a cap or window set
later sees the pilot's spend; the design has the auditor do this (§4.6)
once the control plane leaves the hot path. The records say what the fast
path decided, never what the route asked: the owner's winner (its kind and
charge), or the closed lease's disposition, and the generation and
activity rows carry that charge too. The terminal is durable before the
front door is asked, as today's two-commit settle makes it: the
settle-outbox intent is pending first, with the charge frozen. A terminal
the fast path has not decided (`recorded`, durable in the drain log with
the lease's order still to decide; `failed`; `invalid`; a winner of
another kind; a booking answered to a refund, which has no settle body to
record; no front door in reach) is answered as today's `intent_durable`,
and the drain asks the front door again later (`_apply_leased` in
`services/settle_outbox_apply.py`), since the enclave does not retry a
non-streaming terminal itself. Decided, the records commit in one commit
with the intent resolved, so the row's retention clock is as today's (the
outbox's own rule: armed only once no sibling intent is outstanding), and
so is the refill attachment on the internal surface; a record commit that
fails after the front door decided is answered `intent_durable` too, and
the drain writes the records. The drain marks a row done without asking
the front door once the authorization is settled, and parks a row,
spending no attempt, when the store is away or the fast path has not
decided the terminal: the lease's order decides it by the time the lease
closes, up to the hold's longest life and the grace after an owner
crash, so an intent younger than three hours is asked again after as
long as it has already waited (one second at the soonest, five minutes
at the longest). An older one is asked every five minutes. It spends no
attempt either, but its note is another, its age counts from its
creation, and the overdue alert reports it. One with no creation time,
which that alert cannot report, spends its attempts instead. While a row
younger than three hours is parked, its age is the fast path's time and not drain lag, so
the drain's health (whose p95 age closes async admission for every
workspace past five seconds) leaves it out of its percentiles until the
park falls due and counts it from then. That holds while at most 100
unresolved rows of any kind are between five seconds and about three
hours old; with more, every row's age counts and admission closes. The row
stays in the backlog count, the frozen amount and the oldest age, and its
workspace's own admission still counts its amount. A BYOK terminal (the
key's own provider paid) charges the lease nothing, as today's path books
nothing. A hold admitted whose authorization row then could not be written
is refunded at once, best effort, so it does not wait for the lease to
drain.

The auto-refill check of a customer credit settle waits for evidence of
its booking. The lease's owner decides the charge and the lease's auditor
books it on the credit rows later; the owner may decide a charge past what
the lease holds and store that shortfall after it answers, so until the
auditor books it nothing on the credit rows bounds it. Where payments are
owned, the settle is noted in memory (`services/refill_followups.py`): one
decided here, and one left to the drain (a drain holding the row, the
terminal unread, undecided, its records not written, or written first by
another finalizer). A pass every second reads the authorization by key
until it reads settled, then asks a front door for the authorization's
disposition (`POST /v1/disposition`, a read that writes nothing and asks
no owner), which answers pending until the auditor has stored the winner,
in the one commit that also books its charge. Settled or reaped_snapshot
is booked; refunded or released, or an authorization settled with no
charge, is dropped; pending or no answer is read again after 5 s, then 10,
30 and every 60, for up to four hours. A workspace then gets one check
(`auto_refill.maybe_charge_after_settle`) with the newest booked settle's
idempotency key, which answers for every settle booked before it; a key
already used (a settle noted twice) drops only that settle, and the next
newest is checked. A charge that answers retryable is made again after 30
s, then 1, 2, 5, 10, 20 and 30 minutes, past the claim's own waits. The
settle drain notes each settle right after its apply books the charge,
before it resolves the row, and again when a retry finds the settle
already settled. The internal surface's refill drain
(`services/auto_refill_outbox_drain.py`) checks only on the same evidence:
pending or no answer is read again in a minute with no attempt spent, and
refunded or released resolves the row with no charge. A pass makes at most
200 reads, one workspace (or the settles still to be placed) at most 50 of
them, each step's reserved at its worst case before it is made: two for
the authorization (its typed row, then the legacy entity), seven for a
disposition (the front doors' membership, then two doors' three reads
each), one for the setting and thirteen for the check. A transaction the
store retries can repeat its reads past that, bounded by the store's own
retry. A workspace's due check comes before its polls; a workspace that
did any work goes to the back of the pass, and only one that could afford
nothing stays in front. A restart loses settles noted and not yet checked,
as today's in-process check loses one; the workspace's next settle notes
it again.

The cohort, `pilot_reason` in `services/fastpath_frontdoor.py`, is the
design's §4.11 at its narrowest: a credit-funded key on a standard route,
not streaming, with a verified boot, no service tier,
no key cap or window (alert-only windows included), no strict budget, no
app markup, every candidate priced in credits (a BYOK fallback books no
credit usage, and a lease would charge it); a workspace in the pilot set;
a control plane in a pilot region, with the settle outbox and the durable
activity outbox on (the leased settle writes both in its own commit); and,
as the Go edge has it, no federated (deferred-settlement) key or workspace
(`federated`), no workspace in `async_settle_shadow_workspaces`
(`async_shadow`) and not the synthetic monitor's key (`monitor_key`),
reasons added by the widening's PR 5
(`docs/design/fast-admission-widening.md` §4(c)).
An idempotency key does not exclude a request: the enclave sends one on
every authorize, and a leased authorization replays by its scope exactly
as today's does: the leased authorize writes a `tr_reservation` row that
holds nothing (credit 0, key 0) and carries the scope, the one unique
index both paths claim, so a key used on today's path and then admitted,
or the reverse, or admitted and retried with the pilot turned off, gets
one authorization, two attempts at once conflict on that index, a retry's
hold is given back, and a differing body is 409. The row expires as
today's does: a leased authorization abandoned with no terminal gets
today's lifecycle (the reaper finalizes it released, holding nothing,
while the lease ends the hold at its end of life; a pending outbox intent
keeps the reaper off it), and the leased finalize claims it with the
records, so it retires with them. Everything else stays on
today's path, as does any request the front door does not admit: `off` (the
workspace is not on the fast path's own switch), `busy` (no lease took it),
`invalid`, a front door that failed, or none serving. A request is never
refused for a fast path that is not there.

The front doors are the fleet's serving members, `tr_fastpath_member`, read
from Spanner and cached thirty seconds, so a node a deploy replaces is found
by its new address; each has a breaker (five failures, thirty seconds).
One call tries at most two of them within one budget, the whole call's; one
whose breaker is open is passed over and is no try. With several cells
(`TR_FASTPATH_CELLS`, `fast-admission-regions.md` section 5) it asks its own
region's front doors first, and another cell's only once none of those is left.
A settle that its front door answers `failed` with `Unpublished`, since the full
record was not acknowledged, counts as that front door's failure and goes to the
next.

## The switches

Three, all in the control plane's settings (`config.py`), none on by
default, in the order they are turned on:

1. `TR_FASTPATH_PILOT_WORKSPACES`: the pilot set, Joseph's workspace and,
   from 2026-10-16, one customer's and, from 2026-11-03, P1's synthetic
   workspace (his own, outside async settle admission, for load tests the
   edge answers), by ID.
2. The fast path's own switch for that workspace:
   `fastpathctl -database $DB enable WORKSPACE` (W1). The front door
   answers `off` until it is on.
3. `TR_FASTPATH_PILOT_ENABLED=true`: the client.

`TR_FASTPATH_PILOT_ALL` (a literal in `rollout.sh`; true since the
widening's WS2, 2026-11-09) replaces the
set with every workspace but `TR_FASTPATH_PILOT_EXCLUDE`
(`scripts/deploy/fastpath_lists.sh`, at most 64), the set then empty
(`docs/design/fast-admission-widening.md` §§1, 9 and 11, PR 5). In that
mode each control plane in a pilot region (one with a cell in
`TR_FASTPATH_CELLS`, if that names any) keeps a copy of the switch's
enabled rows, read every 5 s, and asks the front door only for a
workspace a copy younger than 15 s enables; any other request is
`workspace` and takes today's path with no call. It needs the typed
Spanner store, and every async pilot workspace on the exclude list or
`TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES`; the process refuses to
start otherwise. An empty async pilot set admits every workspace but
`TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES`, a leased request taking
no ticket (the widening's §9.1). It moved at the widening's WS2: the set of item 1 is
empty since, its three workspaces stay on the switch and on the enabler's
include list (`TR_FASTPATH_ENABLER_INCLUDE`), and the exclude list names
the probes' workspaces.

`TR_FASTPATH_PILOT_REGIONS` names the regions whose own edge may admit,
`us-central1` and `us-east4`, the second since before it has nodes
(`fast-admission-regions.md`, section 5 rule 7). With more than one region, and
the pilot on, it needs `TR_FASTPATH_CELLS`, or no router starts. That list names
the first region's nodes alone until the second's have been tried, and a router
admits only in a region that both name. `TR_FASTPATH_FRONT_DOOR_TIMEOUT_SECONDS` is the
whole budget of one call, 1.5 s, spent inline on a customer request; past
it the request takes today's path. The front door answers every call within
1.2 s however slow its owner and peer are (`frontdoor.Config.AnswerWithin`,
in which a settle's 0.25 s publish share, an owner's 0.5 s, a peer's 0.25 s
and a terminal's 0.15 s drain log append fit), so the setting is never below
1.2 s and the connection's 0.25 s. A settle's full record publish may run
past its share to 0.7 s (`PublishMax`), still acknowledged before the settle
goes to the owner or the drain log (§4.9 of the design): it then takes the
peer's wait and, past 0.55 s, part of the owner's, which keeps at least
0.35 s, more than the owner's own 0.25 s settle log hedge. A call to an owner
or a peer left less than its wait that does not answer is no evidence for a
withdrawal or a revocation (§4.3), and the terminal goes to the drain log
with the cause `budget`. Before this, a publish past 0.25 s answered the
settle `failed` though the publish succeeded (2026-11-23).

## How it turns off

Any one of: `TR_FASTPATH_PILOT_ENABLED=false` (every new authorize takes
today's path at once; terminals of admitted requests still go to the front
door, which keeps them); `fastpathctl disable WORKSPACE` (the front door
answers `off`, the workspace's leases are revoked and drained, W2); the
workspace removed from the set. A control-plane setting changes with a
deploy; the fast path's switch changes at once.

## What it checks

- The fleet audit (`docs/design/fast-admission-widening.md` §7,
  `docs/runbooks/fastpath-alerts.md`, "The fleet audit"), which retires the
  hourly script: a role of the fast-path service on whichever node owns the
  ring key `fleet-audit`, a pass an hour over every workspace the switch
  names enabled or changed within 26 hours, with `fastpathctl audit`'s
  checks but `-funded`, each fault a `fleet_audit_fault` alert naming the
  workspace and the check, each pass a line as it begins, every 30 minutes
  as it goes and as it ends, whose absence for 90 minutes, or a leased
  workspace unaudited for three hours, is
  `fleet_audit_stale`. It merges dark: it runs once the nodes carry
  `fastpath-fleet-audit = "true"` (`local.fastpath_fleet_audit` in
  `infra/fastpath.tf`, which also turns on the absence policy). Until then,
  and only until its first summary with `complete=true` covers the pilot
  set, `/var/tmp/pilot-audit-hourly.sh` keeps running
  `fastpathctl -database $DB -funded CREDITS audit WORKSPACE` for each
  workspace in the set every hour on the node that carries it, logging to
  `/var/tmp/pilot-audit.log` and writing an alert of kind `other` on any
  problem; it does not survive the node's reset or replacement (the script
  itself is kept in `scripts/fastpath/pilot/`, with the watch's). Once that
  summary is seen, the script is stopped and started on no node again. The
  audit by hand, before and after a switch, stays:
  `fastpathctl -database $DB -funded CREDITS audit WORKSPACE` exits 0,
  CREDITS the sum of the workspace's `total_credits` at the time. It counts
  the workspace's synchronous holds in flight beside its leases' (#1821,
  running from 2026-10-17 05:10Z).
- The counter reconciler's combined identity on the workspace
  (`storage_gcp_counter_reconcile.py`): reservations and bookings of the
  leases with the synchronous holds.
- `fastpathwatch -workspace WORKSPACE` for each workspace in the set, with
  P1's ceilings and `-fresh 15m -window 25m -misses 10`, since one Spanner
  CPU series a few minutes late stopped the first watch (2026-10-16 02:00Z),
  and Cloud Monitoring answers Internal in bursts over a minute long (three
  stops 2026-10-29 01:33Z to 02:22Z); the window covers ten misses of 30
  seconds and the 15 minutes. The spend
  ceiling counts the workspace's whole usage, today's path included, so it
  is set for each workspace above its own expected spend over the watch's
  life.
- The control plane's log line per authorize the pilot took or passed over
  (`fastpath authorize <status>`), and the settle's.
- Cloud Logging: no `fastpath_alert` entries for the workspace.

## Two exposures the pilot carried

Both were fixed (#1784 and #1783, in `afa671dc9`), and the fixes ran on
the nodes only from 2026-10-17: on node 1 from 05:04:49Z and on node 2
from 05:08:55Z, when their resets started `afa671dc9`, the release
pinned before the latest; both nodes reached the latest, `93e69666a`, by
05:10:09Z (`fast-admission-p1-results.md`, "The release the nodes ran").
The pilot's first minutes, from 04:55Z, ran with them:

- A non-streaming hold with no terminal is never released by the owner:
  it has no heartbeats, so adoption skips it and a healthy owner keeps
  renewing its lease past the hold's end of life; it ends when the lease
  drains. The pilot reaches this when a hold is admitted and its
  authorization row is not written and the best-effort refund is not
  taken (logged at error), or when a durable intent is never decided. The
  audit shows such holds; W2's turn-off drains them.
- A refund that reached the drain log (the owner out of reach) became a
  winner with no boot binding, whose pack was never marked done, so the
  lease did not retire. Money was unaffected. Refunds now state their boot,
  and a winner with none no longer holds up its pack.

## What is not in the pilot

Streams (a small share of requests; left out on Joseph's word,
2026-10-16); any workspace but the three in the set; the 503 in place of 402
when a balance's headroom sits in leases (the fallback reserves today, so a
large lease allocation on a small balance can refuse a request today's
path would have taken; each workspace's room is checked before it joins
the set); the enclave
calling the fast path itself; W7's alert policies.

## The state on 2026-10-17

The pilot is live. The control plane in `us-central1` runs it from
2026-10-17 04:55Z (#1793, merged as `d0e4c7169`), for Joseph's workspace
and one customer's; the first request it admitted was the customer's, and
by 05:11Z it had admitted and settled 42 with no warning, and four more
went to today's path when the front door did not admit them. The nodes run
`93e69666a`, checked on their processes, with W7's alert policies applied
and exercised (`docs/runbooks/fastpath-alerts.md`), a watch for each
workspace and the hourly audit on `tr-fastpath-1`.
