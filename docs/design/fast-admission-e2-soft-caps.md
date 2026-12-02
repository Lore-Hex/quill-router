# E2 soft caps: the edge answers a capped key that is far from its cap

Status: built, off (`TR_FASTPATH_PILOT_SOFT_CAPS=off`). Amends
[`fast-admission-e2-decide.md`](fast-admission-e2-decide.md) §3 and §8.1,
[`fast-admission-e2-key-windows.md`](fast-admission-e2-key-windows.md) §9
and
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
§4.6 and §4.11, which keep every key with a lifetime cap
(`limit_microdollars`) on Python (`key.key_cap`). It narrows that exclusion
for one class: a capped key that is not `budget_strict`, while the room
under its cap is at least ten of the request's holds. Every other request of
a capped key stays on Python.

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
the least room among the key's rows >= 10 * the request's hold
```

where the hold is what Python would hold on the key: the request's estimate
(`Decision.Estimate`). Otherwise it passes the request to Python
(`key_cap.near`), which answers it with its own hold or its 402.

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

- deadline `min(arrival + DecideBudget, now + 300 ms)`
  (`WindowReadBudget`). Past it the request passes (`key_cap.unread`);
- the check (§4.4). Anything but an admit passes. Nothing has been admitted
  yet, so nothing is refunded;
- a key with a cap and enforcing windows is checked for both on this one
  read, the cap first (§4.7). The window reader is not asked;
- then `FrontDoor.Authorize`, the insert and the answer, unchanged. The 200's
  `data.timing.spanner_rpcs` counts the read.

The read is inside the decide budget, so decision 12's worst cases are
unchanged.

### 4.4 The check and its pass reasons

`fastpath/internal/keycap`, pure, with no imports from the edge:
`Check(limit, shards, rows, hold) Verdict`. It admits only when every row is
one it reads as Python's writers leave a row, the rows' limits add up to the
cap the cached key carries, and the least room is at least `Factor` (10)
holds. Every sum is overflow-checked.

| Reason | When | Python would |
|---|---|---|
| `key_cap.near` | the least room is below ten holds (the key is near its cap, or past it) | answer: its own hold and a 200, or the 402 |
| `key_cap.unread` | the read failed or ran past its deadline, or the edge has no reader | answer from its own reserve |
| `key_cap.rows` | no rows, not exactly shards `0..n-1` of the cached count, a NULL or negative counter, a negative limit, or rows that disagree on `include_byok` | 402 for a missing row; raise where it reads malformed rows whole |
| `key_cap.config_drift` | a row with no limit, or limits that do not add up to the cached cap: the cap changed since the edge read the key | reserve against the row as it is |
| `key_cap.overflow` | a sum or the product left int64 | compute exactly |

Every row of the table is a pass, so none can make the edge answer what
Python would refuse. The edge never answers a cap refusal: the 402's bytes
stay Python's.

`key.key_cap` remains the reason of a capped key under `off` and `shadow`,
of a strict key with a cap, and of a cap or windows `ParseKey` does not
read, under every mode.

### 4.5 The overshoot, and what bounds it

The edge holds nothing on the key. So:

- Python's cap check cannot see a request the edge answered until it
  settles: it reads `usage` and `reserved`, and an edge request adds to
  neither while it is in flight;
- two requests the edge answers at once cannot see each other either: both
  read the same rows.

**The bound, in plain words.** A key's usage can pass its cap by at most
what the key's edge-answered requests in flight at one moment go on to
cost, less nine holds of the last one the edge let in.

Why. Take the last request of the key that either side admits, at time `t`,
with hold `e`. Python admits when `usage + reserved + e <= cap` on the row
it tries; the edge when `usage + reserved + 10e <= cap` on every row. After
`t` nothing more is admitted. What can still be booked is Python's open
holds, that request, and the edge-answered requests in flight at `t`, which
neither check counted. So final usage is at most the cap, less `9e` when the
edge made the last admission, plus the charges of the edge requests in
flight at `t`, plus what any request settles above its estimate, which
passes a cap today too (§2).

What bounds "in flight at one moment":

- **each such request holds its reservation in one of the workspace's
  leases.** The open holds of a workspace's leases never exceed its trust
  allowance (batched-settlement §4.2 and §4.13), across nodes and keys. So the
  reservations in flight on one key add up to no more than the workspace's
  leases hold;
- **the charge of each is not its reservation.** A request ordinarily
  settles at or below its estimate, and a stream is cut at it. The estimate
  can be above the reservation (the output hold cap). So in money the bound
  is the workspace's leases in flight times the largest ratio of charge to
  hold among those requests, the factor batched-settlement §4.13 already
  uses for a tier's exposure through leases. It equals the leases in flight
  only when every request settles at or below its hold;
- **each was a tenth of the room it saw, at most.** No single edge-answered
  request can cost more than a tenth of the key's remaining room as it was
  when the request was admitted, overruns aside. Passing the cap takes more
  than ten of them in flight together, all admitted against the same room.

For a key with several rows the same holds row by row, and the rows'
overshoots add.

**After an overshoot** the next request reads no room. The edge passes it
(`key_cap.near`) and Python answers the 402. The cap holds from the first
request after the in-flight ones settle.

`TestCappedRequestsInFlightDoNotSeeEachOther` shows the mechanism: fifty
requests answered against room for exactly ten, then the pass once their
usage is booked.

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
  owner cuts it.
- **Strict keys with a cap** are not touched: their reserve also counts
  their windows, in its own transaction, behind its per-key slot.

## 5. The switch

A Python setting, `fastpath_pilot_soft_caps` (`off`, `shadow`, `enforce`;
default `off`; `TR_FASTPATH_PILOT_SOFT_CAPS` in `rollout.sh`, a literal
`off`). It is published in the edge policy as the optional member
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
| enforce | answered when the cap check admits; passed as `key_cap.near`, `.unread`, `.rows`, `.config_drift` or `.overflow` otherwise |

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
passes, reads the rows at about the instant Python makes its own reserve
(within the window reads' five a second), and classes the comparison:

- **Go would admit, Python answered 200:** compared byte for byte
  (`agree_full` or `differ`). Its rows are today's path's
  (`python_not_leased`): Python's hold the estimate on the key, Go's none.
- **Go would admit, Python refused:** `would_admit_python_refused`, which
  pages, as for every key. For a 402 of the cap the critical line carries
  the room and the need Go read. With ten holds of room on every row
  Python's reserve accepts the request on any row, so this means a defect of
  Go's read or arithmetic, or nine holds of the key taken between the two
  reads (a far larger request of the same key authorized by Python in those
  milliseconds). Each one is investigated; no re-read confirms a race here,
  as the windows' does.
- **Go would pass** (any `key_cap.*` reason): Python's 200 is
  `python_answered_go_passed.<reason>`, benign: near the cap Python is the
  one to answer. Its refusal is `passed.<reason>`.
- **No verdict** (no reader, or the limiter): Python's cap refusal is
  `cap_unchecked`, neither an agreement nor a would-admit.

The classes of every capped key's decision are counted in the shadow line's
own `soft_cap` map, and the checks in its `caps` map (`read.made`,
`read.none`, `latency.<bucket>`, `verdict.admit`, `verdict.key_cap.*`). The
decide line carries a `caps` map of its own under `enforce`.
`fastpathwatch edge` reads them as:

| Figure | From |
|---|---|
| `soft_cap_compared`, `soft_cap_agree_full` | `soft_cap`: `agree_full` and `differ` |
| `soft_cap_would_admit_python_refused` | `soft_cap`: `would_admit_python_refused.*` |
| `soft_cap_near` | `soft_cap`: `*.key_cap.near`, whatever Python answered |
| `soft_cap_would_pass` | `soft_cap`: every `*.key_cap.*` |
| `soft_cap_unchecked` | `soft_cap`: `cap_unchecked.*` |
| `soft_cap_reads`, `soft_cap_admits`, `soft_cap_unread` | `caps`: `read.made`, `verdict.admit`, `verdict.key_cap.unread` |

**The gate** is a count gate, as in e2-key-windows §8.3 and e2-strict-keys
§6. `shadow` moves to `enforce` when, over the same span:

- 20,000 cap checks would admit (`soft_cap_admits`), with zero
  `soft_cap_would_admit_python_refused`;
- every `differ` among `soft_cap_compared` is explained by a field the
  capped key does not cause;
- `soft_cap_unread` is under 0.1% of `soft_cap_reads`, and the reads'
  latency p99 is under 50 ms (the `caps` map's latency buckets);
- `key_cap.rows`, `key_cap.config_drift` and `key_cap.overflow` are counted
  and explained.

`soft_cap_near` over `soft_cap_reads` is not a condition. It says how much
of the capped traffic `enforce` will leave to Python.

## 7. Parity vectors

Three files, held fresh by Python tests, read by Go tests:

- **`fastpath/testdata/key_cap_vectors_v1.json`**, written by
  `scripts/fastpath/key_cap_vectors.py` (staleness test
  `tests/test_fastpath_key_cap_vectors.py`; Go readers
  `keycap/vectors_test.go` and `gwstate`'s
  `TestTheKeyCapFactsAreTheVectors`). For each `decide` case the generator
  runs Python's own `reserve_key` over the statement's own text on each row,
  for the request's hold and for ten holds, and
  `key_lifetime_cap_precheck`. The edge admits exactly when Python's
  statement takes ten holds from every row. The generator pins the source:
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
5. Then `enforce`.

## 9. The way back

The setting to `off`, a control-plane deploy. The edge sees it within the
policy's 60 s maximum age and passes every capped key as `key.key_cap`
before any read. Requests it already answered settle through Python as any
leased authorization does. Then e2-decide §9's levers.

## 10. What stays on Python

- **Strict keys with a cap**, and a cap or windows the edge does not read
  exactly: `key.key_cap`, as before.
- **Every request near the cap**, and every one whose rows are in doubt:
  the `key_cap.*` passes.
- **Every refusal.** The edge never answers a 402 for a cap.
- **Every other gate's passes**, `owner.busy`, `budget.spent`, a cold cache
  and the rest.
- **All settlement.** The edge books nothing on a key.
- **Python's own pilot**, which leases no capped key.
- **BYOK**, as for every key.

## 11. Residual differences

1. **The cap is no longer exact** for a key the edge answers: §4.5's bound.
2. **`reserved` on a capped key's rows** counts Python's holds only.
   `GET /v1/key`'s `reserved_microdollars` does not show edge requests in
   flight; their usage appears when they settle.
3. **A sharded key passes on its lowest row.** One row short of ten holds
   passes the key though the others have room. Python's repair evens the
   rows only when every row refuses one of its own requests.
4. **Cap changes.** A lowered, raised or removed cap changes the rows in the
   same commit, so the edge passes the key (`key_cap.config_drift`) from its
   next request until its cache holds the new cap, and Python enforces the
   new one meanwhile. A first cap on a key that had none is seen within the
   key cache's 15 s maximum age, the bound decision 17 accepts for every key
   fact.
5. **No alert of its own.** A burst of `key_cap.unread` only passes more to
   Python. A paging policy for it needs `infra/fastpath_alerts.tf`, which
   this change does not touch; until then the gate and the pass mix show it.
6. **The public docs** do not say the lifetime limit is exact, and should
   say what §4.5 says before `enforce`.

## 12. Spanner cost per answered request

| Path | Cap check | Hold and rows | Locks |
|---|---|---|---|
| Python today, capped key | none apart from the reserve | one transaction: credit reserve, key reserve, two inserts; and the key's release at settle | exclusive on a `tr_credit_balance` row and on the key's `tr_key_limit` row until commit, at authorize and at settle |
| Edge, capped key far from its cap | one strong single-use read of the key's rows | the two-insert commit | none at authorize; the settle's booking as for any leased request |

Under `shadow` the read is the shadow's, at most five a second a node.
Under `off` no row is read.
