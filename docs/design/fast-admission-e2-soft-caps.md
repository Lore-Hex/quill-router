# E2 soft caps: the edge answers a capped key that is far from its cap

Status: built, shadow from 2026-12-04, enforce from the merge of #3221
(`TR_FASTPATH_PILOT_SOFT_CAPS=enforce`), the gate taken before its counts
(§6).
Amends
[`fast-admission-e2-decide.md`](fast-admission-e2-decide.md) §3 and §8.1,
[`fast-admission-e2-key-windows.md`](fast-admission-e2-key-windows.md) §9
and
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
§4.6 and §4.11, which keep every key with a lifetime cap
(`limit_microdollars`) on Python (`key.key_cap`). It narrows that exclusion
for one class: a capped key that is not `budget_strict`, while the room
under its cap is at least ten of the request's holds, and what the answering
node itself answered on the key in the last five minutes on top. Every other
request of a capped key stays on Python.

## 1. Why

The edge passes every request of a key with a lifetime cap to Python
(`key.key_cap`). A read-only measurement found most requests on capped keys
that are not strict far from their cap. For those, Python's cap check can
only say yes, and it costs a locked write of the key's counter row at
authorize and another at settle.

## 2. What Python does for a key with a lifetime cap

- **The configuration.** `limit_microdollars` on the `api_key` entity,
  mirrored in the same commit to `limit_micro` on the key's `tr_key_limit`
  rows, one row for each usage shard. A key with several rows has its cap
  partitioned: each row holds what it has consumed plus a share of what is
  left, and the rows' limits always add up to the cap
  (`storage_gcp_counters.partition_key_limit`,
  [`key-usage-row-sharding.md`](key-usage-row-sharding.md)).
  `include_byok_in_limit` is mirrored as `include_byok`.
- **Authorize** (`routes/internal/gateway.py`, `storage_gcp_authorize.authorize_atomic`):
  - the route passes `skip_key_limit = limit_microdollars is None and not
    budget_strict`, so a capped key always reserves on the key;
  - the reserve is one conditional UPDATE on one row
    (`storage_gcp_counter_dml.reserve_key_statement`):

    ```sql
    UPDATE tr_key_limit SET reserved = reserved + @est
    WHERE key_hash=@kh AND shard=@shard AND limit_micro IS NOT NULL
      AND (@is_byok = FALSE OR include_byok = TRUE)
      AND (limit_micro - usage - IF(include_byok, byok_usage, 0) - reserved) >= @est
    ```

    `@est` is the request's **estimate**, its spend ceiling, never the
    smaller credit reservation: "a key cap counts outstanding spend
    ceilings" (`authorize_atomic`);
  - the rows are tried in a random order. When every row refuses, a key
    with several rows gets one repair: `rebalance_key_limit_headroom` reads
    every row and, if the rows' pooled room covers the estimate, moves
    shares so one row can take it, and the authorize is tried once more;
  - a refusal is 402 `key_limit_exceeded`. A missing row is the same 402
    (`KEY_MISSING`). A row whose `limit_micro` is NULL takes no hold and
    admits (`KEY_NO_HOLD`);
  - the reservation row records `key_reserved_micro = estimate` and the
    row's shard.
- **Settle, refund and reap** release the recorded hold through
  `release_key`: `reserved -= hold`, `usage += actual` (`byok_usage` for a
  BYOK settle), and the windows are booked.
- **Python's own pilot** keeps every capped key off a lease, under every
  mode (`fastpath_frontdoor.pilot_key_capped`).
- **`budget_alert_only`** concerns spend windows alone
  (`spend_windows.enforced_window_limits`). It does not soften the lifetime
  cap: an alert-only key with a cap is held and refused like any capped key.
- **Two overshoots exist today.** A cap committed after the gateway read the
  key misses the requests already in flight (`authorize_atomic`'s note on the
  bounded lifetime-cap TOCTOU). And a catalog text route's settle is capped
  at neither the estimate nor the reservation
  (`authorize_candidates.hold_output_tokens`), so a charge above its
  estimate books past the cap.

## 3. What the earlier designs said, and what replaces it here

[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
§4.6 keeps capped keys synchronous: "on the fast path, a lowered cap could be
overspent by the leases already out". Its remedy for a key that gains a cap
is the key-status fence (§5 invariant 8).
[`fast-admission-e2-key-windows.md`](fast-admission-e2-key-windows.md) §9
leaves lifetime caps out because "they take a key hold whose release the
lease does not model".

Two ways to keep the cap exact at the edge were considered and rejected as
too complex and too slow for what they buy:

- **a key hold written by the edge**: a write of the hottest row a busy key
  has, on every authorize, with its own release at every terminal;
- **a per-key lease**: a share of the cap granted to a node, with its own
  grants, returns and audit.

This note takes neither. The edge writes nothing to the key's rows. It
trades exactness for a margin: it answers only while the key is far from its
cap, and hands every request near the cap to Python, whose check is
unchanged. The price is a bounded overshoot (§4.5), stated here and accepted
by the operator. The fence is not needed: a cap change is seen on the next
request (§4.4, `key_cap.config_drift`), and a first cap on a key that had
none within the key cache's maximum age, as every key fact is.

## 4. The rule

### 4.1 Stated once

For a request in the cohort (credits only) on a key with a lifetime cap that
is not strict, the edge reads the key's `tr_key_limit` rows fresh, computes
on each row the room Python's own reserve statement computes,

```text
room = limit_micro - usage - (byok_usage if include_byok) - reserved
```

and answers the request itself only when

```text
the least room among the key's rows >= 10 * the request's hold + pending
```

where the hold is what Python would hold on the key, the request's estimate
(`Decision.Estimate`), and `pending` is the sum of the estimates this edge
process answered on the key in the last five minutes, which may not be in
the key's usage yet (§4.5). Otherwise it passes the request to Python, which
answers it with its own hold or its 402: `key_cap.near` when the room is
under ten holds, `key_cap.busy` when it holds ten but not the pending sum
too.

Three terms of the room, as Python counts them:

- **settled usage** (`usage`), on the row;
- **BYOK usage** (`byok_usage`), exactly when the row's `include_byok` says
  the key counts it. The request is a credits request (a BYOK candidate
  passes before this, `candidates.byok`), so Python's predicate
  `@is_byok = FALSE OR include_byok = TRUE` holds on every row;
- **Python's in-flight key holds** (`reserved`), the holds of requests
  Python answered and has not settled.

**Why the least row, not the sum.** Python reserves a hold from one row's
share of the cap, and a leased settle books its charge on one row (§4.6).
With ten holds of room on every row, Python's reserve accepts the request on
whichever row it tries first, and the row the charge lands on had room for
it. A key with one row, the default (`usage_shard_count` 1), reads as "room
is at least ten holds".

**Why the estimate, not the reservation.** The lease holds the credit
reservation, at most `HOLD_OUTPUT_TOKENS` of the output budget. Python's key
hold is the estimate, which prices the whole budget. Ten reservations of
room can be less than one estimate, and Python refuses a request whose
estimate does not fit. Checking the estimate keeps "the edge admits only
what Python would" true, and is the stricter of the two.

### 4.2 Facts

`gwstate.ParseKey` gives a key with `limit_microdollars` set a `Cap` (the
limit and the key's `usage_shard_count`), and makes it eligible, only when:

- the limit is a JSON integer from 0 to int64's largest;
- the key is not `budget_strict`;
- its spend windows, if it has any, are ones `ParseKey` reads exactly (each
  an int64 integer, `budget_alert_only` a JSON bool).

Anything else stays `key_limit`, ineligible, as every capped key was. The
key keeps its `Windows`, which gate it as they gate any key (§4.7).
`PilotAt` still answers `key_limit` for every capped key, Python's pilot
reason, so `gateway_key_vectors_v1.json` is unchanged.

A capped key is eligible in the cache under every mode, `off` included, as a
windowed key and a limitless strict key are. So the cache reads and keeps
warm the credit rows of its workspace, and with the read-through wait on
(`-edge-decide-cache-wait`) a capped key's request on a cold credit entry
waits for that read as any eligible key's does. Under `off` no decision
changes: the request passes. Its reason is `key.key_cap` as before, with the
one exception every key in the cache's cohort shares: a wait that times out
passes as `cache.key`.

### 4.3 The read

`store.ReadKeyCap(ctx, keyHash)`: one strong single-use read of the key's
whole prefix of `tr_key_limit`, at most 65 rows, outside any transaction, as
`ReadKeyWindows` is (key-windows §4.3). Columns: `shard, limit_micro, usage,
byok_usage, reserved, include_byok`, then the window columns
`ReadKeyWindows` reads. Every column is read nullable. It writes nothing.

Where it sits in the decide path (`decide_path.go`), after `Decide` and the
in-flight slot of the lookup hash, before the front door is asked:

- first, a key whose pending sum the process cannot give (§4.5) passes
  without the read (`key_cap.untracked`);
- deadline `min(arrival + DecideBudget, now + 300 ms)`
  (`WindowReadBudget`). Past it the request passes (`key_cap.unread`);
- the check (§4.4), with nothing pending. Anything but an admit passes.
  Nothing has been admitted yet, so nothing is refunded;
- a key with a cap and enforcing windows is checked for both on this one
  read, the cap first (§4.7). The window reader is not asked;
- a check that admits, cap and windows, is put to the key's pending sum:
  the check again with the sum, and the estimate charged to the sum, in one
  hold of the sums' lock (§4.5). A room that does not hold the sum too
  passes (`key_cap.busy`);
- then `FrontDoor.Authorize`, the insert and the answer, unchanged. The 200's
  `data.timing.spanner_rpcs` counts the read. If the edge passes the request
  after all (the owner refuses, the insert's scope is taken or it fails), the
  estimate is given back to the sum.

The decide path's gate is the check's admit (`capRead.admits`: the cap's
verdict admits, and the windows' where the key has them), never its reason.
A check that does not admit and names no reason passes as `key_cap.unread`
(`TestACapCheckThatDoesNotAdmitIsPassedWhateverItsReason`).

The read is inside the decide budget, so decision 12's worst cases are
unchanged.

### 4.4 The check and its pass reasons

`fastpath/internal/keycap`, pure, with no imports from the edge:
`Check(limit, shards, rows, hold, pending) Verdict`. It admits only when
every row is one it reads as Python's writers leave a row, the rows' limits
add up to the cap the cached key carries, and the least room is at least
`Factor` (10) holds and the pending sum the caller gives it. Every sum is
overflow-checked. The caller keeps the pending sum (§4.5); the shadow gives
none.

| Reason | When | Python would |
|---|---|---|
| `key_cap.near` | the least room is below ten holds (the key is near its cap, or past it) | answer: its own hold and a 200, or the 402 |
| `key_cap.busy` | the least room holds ten holds, but not with what this node answered on the key in the last five minutes on top | answer, with its own hold |
| `key_cap.untracked` | this node cannot say what it answered on the key lately: it started within the last five minutes, or its table of pending sums is full (§4.5). The rows are not read | answer from its own reserve |
| `key_cap.unread` | the read failed or ran past its deadline, the edge has no reader, or the check came to no verdict | answer from its own reserve |
| `key_cap.rows` | no rows, not exactly shards `0..n-1` of the cached count, a NULL or negative counter, a negative limit, or rows that disagree on `include_byok` | 402 for a missing row; raise where it reads malformed rows whole |
| `key_cap.config_drift` | a row with no limit, or limits that do not add up to the cached cap: the cap changed since the edge read the key | reserve against the row as it is |
| `key_cap.overflow` | a sum or the product left int64, the pending sum's included | compute exactly |

Every row of the table is a pass, so none can make the edge answer what
Python would refuse. The edge never answers a cap refusal: the 402's bytes
stay Python's.

`key.key_cap` remains the reason of a capped key under `off` and `shadow`,
of a strict key with a cap, and of a cap or windows `ParseKey` does not
read, under every mode.

### 4.5 The overshoot, and what bounds it

The edge holds nothing on the key's rows. So Python's cap check cannot see a
request the edge answered until it settles: Python reads `usage` and
`reserved`, and an edge request adds to neither while it is in flight.
Another edge node cannot see it either.

With the ten holds alone, every request of a burst would read the same room
and be answered until the first of them settled, however little room there
was. The overshoot would not shrink with the room, and for a cap that limits
one user's spend that is an abuse path. The pending sum closes it on each
node.

**The pending sum.** Each edge process keeps, in memory, the estimates it
answered on each capped key in the last `CapPendingWindow` (5 minutes), by
key hash (`edge/cappending.go`). The rule counts that sum on top of the ten
holds.

- **Charged at the check.** The estimate is added in one hold of the sums'
  lock with the check itself, so two requests of a key on one node never
  both count room the other takes.
- **Kept once the request's row may exist.** That is decided by the insert,
  not by how the handler ends: from the insert on the charge stays, unless
  the insert itself says it wrote no row. So it stays for a 200, for the
  503 of an insert whose outcome is not known, and for a handler that fails
  after its insert landed (`TestAChargeIsKeptOnceTheRowMayExist`).
- **Given back when the edge passes the request with no row written** (the
  owner refuses, the insert's scope is taken or it fails). Python then
  answers and holds the estimate on the key's row, where the next read sees
  it. A charge is given back once: a second give-back of it takes nothing
  from the sum.
- **Never taken out by a settle.** It ages out, between 5 minutes and
  5 minutes 30 seconds after it was charged (the window is kept in ten
  buckets). Until then a settled request counts twice, in the key's usage
  and in the sum. That only passes more to Python.
- **Local.** No Spanner write, nothing shared between nodes, nothing kept
  across a restart.
- **Never taken for zero when it is not known.** For one window after it
  starts, a process passes every capped key (`key_cap.untracked`): the
  process before it on that node may have answered on any key. The table
  holds at most 16,384 keys with a sum. When it is full, a key without one
  is passed (`key_cap.untracked`) until a sum ages out. No sum younger than
  the window is dropped to make room.

**Why five minutes.** The window has to cover the time from the edge's
answer to the charge reaching the key's usage: the request's run at the
provider, then Python's settle commit, and when that commit fails the
drain's, which starts 60 s later. No constant of the fast path bounds that
for an ordinary request. The one bound there is, a hold's longest life
(`store.Config.MaxLife`, 2 h 20 min), would keep a busy key's last two hours
of spend on top of its usage and pass most of its traffic. So the window is
a named constant of its own. Five minutes covers a request that is not a
long stream, with its settle and the drain's first delay.

**The bound, in plain words.**

*One node.* When a node answers a request of a key, the estimates it has
answered on that key in the last five minutes, this one included, add up to
at most the room it has just read, less nine of this request's holds. The
room it read is what is left under the cap after everything that has settled
and everything Python holds. So what one node has answered and not yet seen
settle is never more than the room that was left when it last answered, as
long as none of those requests has outlived the window (below). A burst
against room for exactly ten holds gets one answer from the node, and
against room for twenty, eleven
(`TestABurstOnACappedKeyIsAnsweredOnlyToTheRoom`).

*The fleet.* Each edge process bounds its own answers and no more.
Processes do not see each other, so each of n can fill the room it reads.
Python's own admissions are exact against the rows, but the rows do not
carry edge requests in flight, so Python can fill that room too.

The room is not fixed while a burst lasts. It grows when holds of Python's
are refunded, or settle below their estimate. Take a cap of 100 with
nothing used and 90 held by Python: the room is 10. The holds are refunded
and the room is 100. One process then answers up to 91 while Python fills
the 100.

So a burst can pass the cap by at most n times the largest room a process
reads while the burst lasts, where n is the number of edge processes
answering for the key. That room is never more than what is unspent under
the cap. It is not bounded by the room that was left when the burst began.
A key with under ten holds of room is not answered by any process.

*Afterwards.* Once the answered requests settle, every node reads the key
under ten holds and passes it (`key_cap.near`), and Python answers the 402
from the first request past the cap.

**What stays outside the bound.**

- **A charge above its estimate.** A settle that books more than the
  estimate passes a cap on Python's own path too (§2).
- **A request that runs longer than the window.** Its estimate leaves the
  pending sum while it is still unsettled, and the node can then answer
  again against the same room. A key whose requests all outlive the window
  can be answered up to the room once in every window, on every node, for as
  long as they run. In practice that is a long stream, where the policy lets
  the edge decide streams at all, or a request that takes more than five
  minutes to finish. `TestAnswersAgeOutOfACappedKeysPendingSum` shows it:
  with nothing settling, the second request is passed for five minutes and
  then answered.
- **A request that ended in time and was booked later than the window.**
  The estimate leaves the sum five minutes after the answer whether or not
  the charge is on the key by then. Two bookings can come later: a settle
  the drain makes after an outage, and a reaped stream's last snapshot,
  which is booked at the hold's end of life.

**What the workspace's leases bound, and what they do not.** Each request
the edge answers holds its reservation in one of the workspace's leases, and
the open holds of a workspace's leases never exceed its trust allowance
(batched-settlement §4.2 and §4.13). That bounds the workspace's open holds,
across its keys and the nodes, and nothing more. It does not bound a key's
overshoot:

- the lease holds the reservation, and the key is charged up to the
  estimate, which can be larger (§4.1);
- the hold is open only until the lease decides the request's terminal. The
  booking on the key is a later commit of Python's (`forward_terminal`, then
  `typed_finalize_leased_result`), and when that commit fails the drain
  makes it after its first delay. In that gap the charge is neither an open
  hold nor on the key's usage.

The pending sum has no such gap: it is charged at the check and kept for the
window, whatever the lease has decided.

**Under `shadow`** the edge answers nothing, so no sum is kept, and the
shadow's check counts nothing pending (§6).

`cappending_test.go` holds each statement: the burst, in turn and at once;
ageing out; a key that is not tracked passed before any read, after a start
and with the table full; two keys not sharing a sum; the estimate given back
on a pass and kept on an answer; and sums past int64.

### 4.6 Settlement

An edge-answered request is a leased authorization: the two rows of
e2-decide §5, the reservation row holding nothing (`credit_reserved_micro`
0, `key_reserved_micro` 0, key shard 0). Python settles it as any leased
authorization, and no ledger write changes for this design:

| Terminal | What the key's rows see |
|---|---|
| authorize | nothing |
| success | `typed_finalize_leased_result` books the charge through `_release_key_or_skip_deleted` with hold 0: `usage += actual`, `reserved` untouched, the windows at the settle instant, on the row `leased_key_usage_shard(authorization_id, usage_shard_count)` |
| refund | nothing |
| reap of a stream's last snapshot | the same booking, at the lease's charge |
| drain | `_apply_leased` calls the same method with the frozen charge |

The release statement's guard is `reserved >= @hold` with a hold of 0, so it
never fails for want of a hold and never drives `reserved` below zero.
Settlement does not need a row's limit to cover its usage
(`partition_key_limit`'s note), so a charge that takes a row past its share
of the cap books in full.

`tests/test_fastpath_soft_cap_settle.py` proves each line: the charge on the
key's usage, on one row and on several; Python's own holds beside it
untouched and released by Python's settle; a refund; usage past the cap
booked and Python's reserve refusing from then on; and the route's settle,
the outbox drain and the reaper over a capped key.

### 4.7 Alert-only keys, BYOK, windows, streams

- **`budget_alert_only` with a cap.** Python holds and refuses on the cap as
  for any capped key; the flag only stops window enforcement. The edge does
  the same: the cap check applies unchanged, the alert-only windows are not
  checked (as on an uncapped key), and the leased settle sends the window's
  alert email as today.
- **`include_byok_in_limit`.** The edge does not read it from the cached
  body. It reads the rows' `include_byok`, as Python's reserve does, fresh
  for each request: BYOK usage counts against the room exactly when the row
  says so, and rows that disagree pass (`key_cap.rows`). A BYOK request never
  reaches the check.
- **A cap and spend windows.** The key must pass both gates: the soft caps'
  mode and the key windows' mode at the end of `Decide`, and then the cap
  check and the window check on the one read. The cap comes first, as it
  does in the key's fact order.
- **Streams.** A stream on a capped key is composed and leased as any
  stream. Its hold in the check is its estimate, which is also where its
  owner cuts it. A stream that runs longer than the pending window is §4.5's
  open case.
- **Strict keys with a cap** are not touched: their reserve also counts
  their windows, in its own transaction, behind its per-key slot.

## 5. The switch

A Python setting, `fastpath_pilot_soft_caps` (`off`, `shadow`, `enforce`;
default `off`; `TR_FASTPATH_PILOT_SOFT_CAPS` in `rollout.sh`, a literal,
`off` until 2026-12-04, `shadow` from then, and `enforce` from the merge
of #3221). It is published in the edge policy as the optional member
`fastpath_pilot_soft_caps`, as `fastpath_pilot_strict_keys` is:

- the publisher writes the member only when the setting is not off, so the
  off body is byte for byte the body from before the member existed;
- Go reads the member absent as off, and refuses `"off"`, null and anything
  else, as Python's parser does.

Only the publisher reads the setting. Python's own pilot keeps every capped
key out under every mode: its leased branch reads no `tr_key_limit` row.

| Mode | A capped key that is not strict |
|---|---|
| off (absent) | passes as `key.key_cap` at the key's place in the fact order, today's answer, composed for no shadow, its rows never read |
| shadow | goes on through every gate. `key.key_cap` is its decision gate, so the full shadow composes the answer Go would give, makes the cap check off the request path, and compares. Any pass after the key's facts reads `key.key_cap`, so the pass mix is unchanged. The decide path reads no rows |
| enforce | answered when the cap check admits; passed as `key_cap.near`, `.busy`, `.untracked`, `.unread`, `.rows`, `.config_drift` or `.overflow` otherwise |

**Off is provably today.**
`TestSoftCapsOffIsTheDecisionOfBefore` holds, with the member absent: every
capped golden passes `key.key_cap` with no decision composed; a capped key
passes `key.key_cap` whatever the other two key modes, its rows or a later
gate would say; and for every golden whose key has no cap the edge reads,
`shadow` and `enforce` decide exactly what absent decides.
`TestEveryGoldenCaseThroughTheDecidePath` runs every golden under the
goldens' policy, which carries no member. The decide path reads no rows
under `off` or `shadow` (`TestTheCapCheckDecidesACappedKey`).

## 6. Shadow accounting and the gate

Under `shadow` the full shadow follows each capped key's request the edge
passes. It reads the key's rows at the hand-off, when it begins to follow
the request and before Python's authorize has run. That is not the instant
of Python's own reserve: the rows Python reserves against can be later than
the ones Go read by as long as Python's authorize takes, and that is how
wide the race below is.

The shadow answers nothing, so it keeps no pending sum and checks with
nothing pending.

Its reads are bounded apart from the window reads', each by a bucket of its
own, five a second a node: one for the cap checks and one for the re-reads
below. So capped traffic takes no read from a window check or from the
confirmation of a window race
(`TestCapReadsAndWindowReadsDrawOnLimitersOfTheirOwn`).

The comparison is classed:

- **Go would admit, Python answered 200:** compared byte for byte
  (`agree_full` or `differ`). Its rows are today's path's
  (`python_not_leased`): Python's hold the estimate on the key, Go's none.
- **Go would admit, Python refused the cap** (a 402 that says
  `key_limit_exceeded`): a cap race candidate. With ten holds of room on
  every row Python's reserve accepts the request on any row, so either Go's
  read or arithmetic is wrong, or the room was spent between Go's read and
  Python's reserve. One strong read more of the key's rows, right after
  Python's answer, settles it:
  - **`cap_race`**, counted and never paged, only when the rows are still
    exactly the cached shards, their limits still add up to the cached cap,
    and Python's own predicate now fails for this request's hold however it
    is tried: the largest row's room and the rows' rooms together are both
    below the hold (`keycap.Refuses`; Python's repair moves shares when the
    rows together cover the hold). The room Go read is gone;
  - **`would_admit_python_refused`**, which pages, when the rows still take
    the hold: Python refused what the rows hold;
  - **`cap_race_unconfirmed`**, which pages as a would-admit does, for
    anything else: no re-read (the limiter, a failed or late read), rows
    that are no longer the cached cap's (shards, drift, an overflow), or a
    reading of the rows the shadow does not know (`other`). The `caps` map
    says which (`race.unconfirmed.<why>`). Confirmed is a reading of its
    own, never what an empty or unlisted reason comes to
    (`TestAReReadingTheShadowDoesNotKnowConfirmsNoRace`).

  Every candidate writes one line to the edge's log, the confirmed race
  too, which pages nobody:

  ```text
  fastpath edge decide shadow cap race: class=<class> key=<first 8 characters of the key hash> hold=<estimate> room=<first read> need=<first read> reread_most=<largest row room> reread_pooled=<rows together> why=<outcome>.<why> <snapshot and policy>
  ```

  `reread_most` and `reread_pooled` are `none` where the re-read gave no
  rooms. `why` is `confirmed.no_room`, `refuted.room` or
  `unconfirmed.<why>`. A node writes at most 20 such lines a period; past
  that the counts still carry each race. The page for a refuted or an
  unconfirmed race carries the same figures beside the first read's room
  and need (`TestACapRacesLineIsWhatAReaderNeeds`).
- **Go would admit, Python refused anything else:**
  `would_admit_python_refused`, which pages, as for every key.
- **Go would pass** (any `key_cap.*` reason): Python's 200 is
  `python_answered_go_passed.<reason>`, benign: near the cap Python is the
  one to answer. Its refusal is `passed.<reason>`.
- **No verdict** (no reader, or the limiter): Python's refusal that says
  `key_limit_exceeded` is `cap_unchecked`, neither an agreement nor a
  would-admit. A 402 whose body was not read keeps its class
  (`would_admit_python_refused.402.unread`): it may be a credit refusal.

The classes of every capped key's decision are counted in the shadow line's
own `soft_cap` map, and the checks in its `caps` map (`read.made`,
`read.none`, `latency.<bucket>`, `verdict.admit`, `verdict.key_cap.*`,
`admit.answered`, `near.cap_refused`, `race.confirmed`, `race.refuted`,
`race.unconfirmed.<why>`). The decide line carries a `caps` map of its own
under `enforce`. `fastpathwatch edge` reads them as:

| Figure | From |
|---|---|
| `soft_cap_compared`, `soft_cap_agree_full` | `soft_cap`: `agree_full` and `differ` |
| `soft_cap_would_admit_python_refused` | `soft_cap`: `would_admit_python_refused.*` |
| `soft_cap_race` | `soft_cap`: `cap_race.*` |
| `soft_cap_race_unconfirmed` | `soft_cap`: `cap_race_unconfirmed.*` |
| `soft_cap_near` | `soft_cap`: `*.key_cap.near`, whatever Python answered |
| `soft_cap_would_pass` | `soft_cap`: every `*.key_cap.*` |
| `soft_cap_unchecked` | `soft_cap`: `cap_unchecked.*` |
| `soft_cap_reads`, `soft_cap_unread` | `caps`: `read.made`, `verdict.key_cap.unread` |
| `soft_cap_admits` | `caps`: `admit.answered`, the checks that admit whose request Python's own cap check answered: a 200 it authorized afresh, or a 402 that names the cap. A 5xx, a 429, a credit refusal, an answer not read and an idempotent replay never reached that check, and are not counted |
| `soft_cap_near_python_refused` | `caps`: `near.cap_refused`, the checks that passed as `key_cap.near`, and no other reason, where Python answered the cap's 402 |
| `soft_cap_near_python_refused_keys` | the shadow's dropped line: `soft_cap_near_refused_keys`, the distinct keys among those comparisons. It is a node's figure since its shadow started, at most 1,000, taken as `distinct_keys` is: the largest of a set begun at or after the span's start, never a sum. Only the number is logged |

**The gate** is a count gate, as in e2-key-windows §8.3 and e2-strict-keys
§6. `shadow` moves to `enforce` when, over the same span:

- 20,000 `soft_cap_admits`, with zero
  `soft_cap_would_admit_python_refused` and zero
  `soft_cap_race_unconfirmed`;
- at least 100 `soft_cap_near_python_refused`, across at least 10 keys
  (`soft_cap_near_python_refused_keys`). Zero would-admits says nothing
  unless Python's cap refusals were seen on requests the shadow checked,
  and Go passed them; and one spent key retried would meet the count alone
  in seconds;
- every `soft_cap_race` is read, from its line in the edge's log
  (`fastpath edge decide shadow cap race:`, above). A confirmed race is
  counted and does not reset the gate;
- every `differ` among `soft_cap_compared` is explained by a field the
  capped key does not cause;
- `soft_cap_unread` is under 0.1% of `soft_cap_reads`, and the reads'
  latency p99 is under 50 ms (the `caps` map's latency buckets);
- `key_cap.rows`, `key_cap.config_drift` and `key_cap.overflow` are counted
  and explained.

`soft_cap_near` over `soft_cap_reads` is not a condition. It says how much
of the capped traffic `enforce` will leave to Python.

**Taken before its counts (the operator).** The setting moved to `enforce`
with #3221, on the operator's decision, before the counts above were met.
By then `fastpathwatch edge` had read:

- `soft_cap_admits` well below the 20,000 asked, with no
  `soft_cap_would_admit_python_refused`, no `soft_cap_race` and no
  `soft_cap_race_unconfirmed`;
- no `soft_cap_near_python_refused`, on any key. No capped key the shadow
  checked came within ten holds of its cap, so no check was put to a cap
  refusal of Python's: the count gate's second condition, the one that
  gives the first its meaning, is the one least met;
- no `soft_cap_unread`, and every read under 50 ms;
- every check admitted, so no `key_cap.rows`, `key_cap.config_drift` or
  `key_cap.overflow` was counted;
- one `differ` among the `soft_cap_compared`, on `candidates` and
  `candidate_prices`: the provider list, and its prices, the routing
  snapshot gave the request's model. The capped key does not cause it. The
  I1 shadow, which reads no key facts, counted a `candidates` differ on the
  same node just before it; it came while two routing snapshots were live
  across the fleet; and the decide shadow's other `candidates` differs over
  the same period were all on keys the soft caps do not cover.

The way back (§9) is unchanged, and the two items §11 item 7 held for
`enforce` came with it. The chat page's member keys, whose limit is an
allowance the soft caps' overshoot would break, carry
`python_admission_only` (#3228), so the edge answers none of them (§10);
that change, and an edge release that reads the field pinned on every
node, came first.

**What the gate cannot see.** Under `shadow` Python holds every request, so
the rows carry everything in flight and no request goes unseen. The gate
therefore observes nothing of §4.5's overshoot, neither a burst nor what
the pending sum does about it. Its admit count also overstates what
`enforce` will answer: a check that would be `key_cap.busy` or
`key_cap.untracked` under `enforce` is an admit here.

## 7. Parity vectors

Three files, held fresh by Python tests, read by Go tests:

- **`fastpath/testdata/key_cap_vectors_v1.json`**, written by
  `scripts/fastpath/key_cap_vectors.py` (staleness test
  `tests/test_fastpath_key_cap_vectors.py`; Go readers
  `keycap/vectors_test.go` and `gwstate`'s
  `TestTheKeyCapFactsAreTheVectors`). For each `decide` case the generator
  runs Python's own `reserve_key` over the statement's own text on each row,
  for the request's hold, for ten holds, and for ten holds with the case's
  `pending` on top. The edge admits exactly when Python's statement takes
  ten holds and the pending sum from every row, and is `key_cap.busy` when
  it takes the ten holds alone. The pending sum has no counterpart in
  Python, which holds what it answers on the key's row: the generator picks
  the number, and what it asks of the edge is plain arithmetic put to the
  same statement. The generator pins the source:
  the route's `skip_key_limit` and `key_capped`, the key hold being the
  estimate, the leased settle's key release holding 0, and the reserve
  statement itself. A change to any fails CI until the vectors and this note
  follow. Its `facts` cases hold `ParseKey`'s reading of capped bodies.
- **`authorize_cases_v1.json`** (`scripts/fastpath/authorize_vectors.py`)
  gains capped keys Python's route answered: far from the cap, at exactly
  ten holds and one microdollar under, with room for one hold, under one
  hold (402), room taken by Python's holds, BYOK usage counted and excluded,
  no row (402), a row with no limit, a row whose limit is not the entity's,
  two shards, two shards with one spent, a cap with a window, and a cap with
  alert-only windows. Each records the key's rows as Python's world held
  them (`key_cap_rows`) and, for a 200, Python's own answer and rows
  (`shadow`).
- **`edge_policy_v1`**: unchanged, the member absent.

`TestTheSoftCapGoldensUnderEachMode` checks that Go's composition staged
under Python's ids is Python's 200 byte for byte, that Python's reservation
row holds the estimate on the key where Go's holds nothing, and that the cap
check admits no golden Python refused.
`TestTheSoftCapGoldensThroughTheDecidePath` and
`TestTheSoftCapGoldensThroughTheShadow` run the same goldens through the
edge under `enforce` and `shadow`.

## 8. Rollout

A node on the previous edge release refuses a policy that carries a member
it does not know, and then passes everything (`cache.policy`). So the
member is published only once every node reads it:

1. Merge this change with the setting `off`. The control plane publishes no
   member; nothing changes on any node.
2. Release the edge from that commit and pin the release on every node
   (`infra/fastpath.tf`, a change of its own). With the member absent the
   new release decides what the old one decides (§5).
3. Set `TR_FASTPATH_PILOT_SOFT_CAPS=shadow` and deploy the control plane.
4. Watch the gate (§6).
5. Then `enforce`, with the two items of §11 item 7, once the pinned
   release reads `python_admission_only` (§10). Taken with #3221, before
   the gate's counts (§6).

## 9. The way back

The setting to `off`, a control-plane deploy. The edge sees it within the
policy's 60 s maximum age and passes every capped key as `key.key_cap`
before any read. `shadow` stops the edge answering capped keys as well,
and keeps the comparison (§5), but it still publishes the member. The
setting goes to `off` before any node is pinned back
to a release from before #3109 (`ddde9504f`): such a release refuses a
policy that carries the member, and passes every request as
`cache.policy`, every gate off, until it sees a policy without it. A release
from before #2904 (`e1ed7b362`) also refuses `fastpath_pilot_strict_keys`,
so it needs that setting off as well. Requests the edge already answered
settle through Python as any leased authorization does, and their pending sums age out unread. Then
e2-decide §9's levers.

## 10. What stays on Python

- **Strict keys with a cap**, and a cap or windows the edge does not read
  exactly: `key.key_cap`, as before.
- **Keys Python admits alone** (`ApiKey.python_admission_only`, #3228):
  `key.key_cap` under every setting, with a cap or without, whatever else
  the key carries; a value the edge cannot read is `key.key_shape`. The
  chat page's keys for workspace members carry it. Their limit is the
  member's allowance of $5 in any 24 hours, and a member who reissues has
  the old key frozen at what its rows show and gets the rest of the
  allowance on a new key. The rows show no request the edge answered and
  has not settled, so on a soft-capped key each reissue would hand out
  again what those requests will spend
  (`chat_browser_key._issue_member_key`, fact 0). An edge release from
  before the field ignores it, and under `enforce` would answer such a
  key, so `enforce` needs a pinned release that reads it
  (`tests/test_fastpath_python_admission_only.py` holds CI to that).
  Owners' and admins' chat keys stay soft-capped: they can create keys
  anyway, and the limit only bounds a leaked one.
- **Every request near the cap**, every one whose rows are in doubt, and
  every one a node cannot fit beside its own recent answers or cannot count:
  the `key_cap.*` passes.
- **Every refusal.** The edge never answers a 402 for a cap.
- **Every other gate's passes**, `owner.busy`, `budget.spent`, a cold cache
  and the rest.
- **All settlement.** The edge books nothing on a key.
- **Python's own pilot**, which leases no capped key.
- **BYOK**, as for every key.

## 11. Residual differences

1. **The cap is no longer exact** for a key the edge answers. §4.5 gives the
   bound: one process's unsettled answers never exceed the room it read
   when it last answered, and a burst can pass the cap by at most the
   largest room a process reads while it lasts, once for each edge process.
2. **A request that runs past the pending window, or is booked later than
   it,** is outside that bound
   (§4.5). One window for every request is the choice here. A longer window
   for streams alone would close most of that gap at the cost of passing
   more of a streaming key's traffic; it is left for the operator to decide
   before `enforce` on a key population that streams. **Kept for
   `enforce` (#3221):** the operator kept the one five-minute window for
   every request, streams included.
3. **After a restart a node passes every capped key for five minutes**
   (`key_cap.untracked`), and so does a deploy of the edge, node by node.
   The pass mix shows it.
4. **`reserved` on a capped key's rows** counts Python's holds only.
   `GET /v1/key`'s `reserved_microdollars` does not show edge requests in
   flight; their usage appears when they settle.
5. **A sharded key passes on its lowest row.** One row short of ten holds
   passes the key though the others have room. Python's repair evens the
   rows only when every row refuses one of its own requests.
6. **Cap changes.** A lowered, raised or removed cap changes the rows in the
   same commit, so the edge passes the key (`key_cap.config_drift`) from its
   next request until its cache holds the new cap, and Python enforces the
   new one meanwhile. A first cap on a key that had none is seen within the
   key cache's 15 s maximum age, the bound decision 17 accepts for every key
   fact.
7. **Due with the change that sets `enforce`, and made with it (#3221):**
   - **an alert for `key_cap.unread`.** A burst of it only passes more to
     Python. `TR Fast path: key_cap.unread sustained`
     (`infra/fastpath_alerts.tf`) pages when the decide line's `caps` map
     counts a check passed unread in five or more node-minutes of an hour,
     summed over the nodes: more than a lone slow read or a short Spanner
     stall makes;
   - **the public docs.** The spend-controls guide
     (`spend_controls_docs.html`) says what §4.5 says: a key's lifetime
     limit can be passed briefly by requests in flight, by at most its
     unspent limit for each server admitting its requests, and by more for
     a request that runs past five minutes or is booked late.

## 12. Spanner cost per answered request

| Path | Cap check | Hold and rows | Locks |
|---|---|---|---|
| Python today, capped key | none apart from the reserve | one transaction: credit reserve, key reserve, two inserts; and the key's release at settle | exclusive on a `tr_credit_balance` row and on the key's `tr_key_limit` row until commit, at authorize and at settle |
| Edge, capped key far from its cap | one strong single-use read of the key's rows | the two-insert commit | none at authorize; the settle's booking as for any leased request |

Under `shadow` the reads are the shadow's: at most five cap checks a second
a node, and at most five re-reads a second for cap races. Under `off` no row
is read. Under `enforce` a key that is not tracked (§4.5) is passed without
the read.
