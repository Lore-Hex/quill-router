# E2 decide: Go authorizes the cohort

Status: contract. This is the shared contract for E2 of
[`fast-admission-enclave-direct.md`](fast-admission-enclave-direct.md): the
Go edge answers an authorize for the cohort itself, writes the two rows
Python's leased path writes, and proxies everything else to Python
unchanged. Python keeps settle, heartbeat, disposition, the reaper and every
refusal. The pull requests below build against this document in parallel;
a change to anything here is a change to this document first.

Everything stays dark until the last step: each piece merges and deploys
behind a setting or flag that is off, and the edge decides for a workspace
only when a node flag, a decide row and Python's own pilot set all say so.
The two risks that decide the order of work are idempotency fingerprint
parity (a mismatch turns an enclave retry into a 409) and byte parity of the
authorization row payload that Python settles from.

Line citations are against `origin/main` at `bc5a19c16`.

Status (G11): live. The decide path (`-edge-decide`) and its
full-response shadow (`-edge-decide-shadow`) are on on both fast-path
nodes, the control load balancer sends the enclaves' authorizes through the
edge, Python's pilot set is in all mode since 2026-11-09, and the wildcard
decide row is on for every GCP region since 2026-11-15
(`fast-admission-widening.md` §8.2), so the edge answers the cohort for every
workspace the switch enables. Settle, heartbeat, disposition, the reaper and
every refusal are still Python's.

## 1. What Go answers

A 200 for a request in the cohort, byte-compatible with Python's on what the
enclave decodes, and Python's exact 503 when its own insert's outcome is
unknown. Nothing else: every refusal Python would make, every request
outside the cohort, every cold or stale cache and every owner answer but
`Admitted` goes to Python unchanged, as E1 proxies today.

The flow, per request, in this order:

1. The E1 checks: internal token, boot signature (`edge.go:294`,
   `ServeHTTP`).
2. Parse the body as `GatewayAuthorizeRequest` strictly (§3, §8.2); any
   doubt passes.
3. Look up the cached facts: key by `api_key_lookup_hash`, workspace,
   edge policy, routing snapshot, decide copy. Any cold or stale cache
   passes and fills in the background; with the read-through on (decision
   2), a cold or stale key or credit entry first waits a bounded time for
   that fill, and passes only if it does not land in time.
4. Gate on the facts (§3).
5. `Snapshot.Evaluate`: `Answered`, every candidate priced in credits, no
   estimated-usage model.
6. Compose everything but the envelope (§5, §6).
7. `FrontDoor.Authorize` in process. Anything but `Admitted` passes.
8. Insert the two rows in one read-write transaction with a 1.5 s deadline
   (§8.4); after an `AlreadyExists`, or an error after which the commit may
   have applied, the store reads our authorization back by id once, with
   its own 0.5 s: `Inserted` and `Landed` (the row read back is ours) answer
   200; `ScopeTaken` and `Failed` refund and pass; `Unknown` (no row of ours
   found, or the read failed) answers Python's 503, the hold kept.
9. Render: append `timing` (§6) and write the bytes.

## 2. Decisions

1. **What Go answers.** Only 200 admissions, plus Python's exact 503 for an
   unknown insert outcome: status 503, `Retry-After: 1`, body
   `{"error":{"code":503,"message":"Authorization unavailable; retry","type":"service_unavailable","source":...},"data":{"timing":{...}}}`
   as `api_error` renders it (`gateway.py:1794-1807`) and the timing
   decorator's `_scope` extends it with a top-level `data.timing` beside
   `error` (`gateway_timing.py:86-107`); the exact bytes, timing aside, are
   P1's `unavailable` golden case. Every refusal and every owner non-admit
   is proxied to Python unchanged.
2. **Key snapshot.** Go reads Spanner itself (the same `tr_entities` it
   reads boots from): a strong refresh every 5 s of each entry used in the
   last minute, 15 s maximum age, a cold miss passes, and a Python 401, 402
   or 403 (or a pause 503) for a cached lookup hash evicts the key and its
   workspace. A 402 that names the key's own lifetime limit
   (`key_limit_exceeded`, read from an unencoded body of at most 4 KiB; a
   longer or encoded body is not read) evicts the key alone: the cap check
   reads the key's rows strongly on every request, so the refusal says
   nothing stale of the workspace, and a capped key retrying at its cap
   would otherwise drop its workspace's other keys and credit entry on every
   retry. Which eviction an answer calls for is read once, from the answer
   as Python sent it, and the decide path and the decide shadow (which
   share the cache) both evict by that one reading. Nothing is read ahead:
   the answer passes to the enclave as it comes, and the eviction comes
   when its body ends (with a declared length, in the read that brings its
   last bytes, before they are passed on), fails or is closed; a body
   declaring more than 4 KiB is not read at all, and one with no declared
   length is settled as not read in the read that takes it past 4 KiB. No
   per-key publisher and no new signing key.
   **Read-through (2026-11, `-edge-decide-cache-wait`, off by default).**
   An entry unused for a minute is not refreshed and is stale 15 s later,
   so a key whose requests reach a node more than about 75 s apart finds
   it stale on every request and passes (`cache.key`); with two nodes
   behind the balancer each sees about half of a key's requests, which
   widens its gaps. Most misses are this expiry between sparse requests;
   Python's refusals evicting a workspace's keys (`cold.evicted`) are the
   next cause. The decide line names each miss (`cache_miss`). With the wait
   set (at most 250 ms, `edge.MaxCacheWait`), a miss waits for the strong
   read it starts anyway (`gwstate.Cache.LookupWithin`) on a timer of that
   length, started after the first look and cancelled by nothing else (the
   lookup has no request context), so a wait that times out, counted when
   its timer fires, can measure slightly over the setting
   (`cache_wait_ms_max`). The wait is spent inside the decide budget
   (`DecideBudget`, 1.5 s from the request's arrival) and never extends it.
   The miss is decided on what that read found;
   a read slower than the wait passes as before, and nothing seen at or
   past the wait's monotonic deadline is taken, on every path (the first
   look, a read done then, the last look): such a wait is timed out, and a
   timed-out wait is never usable and none of its facts is read.
   What it returns is judged at the request's instant, never the cache's
   clock, exactly as a lookup without a wait is. It adds no read, and
   decides on nothing a fresh hit would not: the read began after the
   request arrived or within the 15 s maximum age of it, a revoked key or
   paused workspace reads as such, a lookup hash with no key is a fresh
   negative entry (`key.missing`), and an eviction during the wait
   discards the read. Decision 17's bound is unchanged. The decide shadow
   never waits. Two alternatives were set aside. Keeping idle entries
   refreshed longer works only up to the window kept, costs a strong read
   every 5 s for each key kept whether it is used again or not, and so
   grows with the number of sparse keys rather than with the misses, and
   it does nothing for an evicted or new key. A longer maximum age would
   need another way to honour a revocation within decision 17's bound,
   such as a key-status version the edge could check cheaply on each
   request; no such version exists (a revocation feed is E4's), so it is
   not done.
3. **Flow.** Gate on cached cohort facts, then the evaluator (`Answered`,
   all candidates Credits, no estimated-usage model), then compose, then
   `FrontDoor.Authorize` (non-`Admitted` passes), then the insert with a
   1.5 s deadline and, when its error proves nothing, its one read-back by
   id: `Inserted` and `Landed` answer; `ScopeTaken` refunds and passes;
   `Failed` refunds and passes; `Unknown` answers 503 with the hold kept.
   Which commit errors are which is §8.4: only an error that proves nothing
   applied is `Failed`. No scope pre-read: the
   unique index `tr_reservation_by_idemp` arbitrates. No key presented:
   mint a uuid4, as Python does (`gateway.py:1119-1120`).
4. **Fingerprint.** Pass any body with a JSON float or exponent anywhere
   but a `provider.max_price` limit (the evaluator reads those from their
   literals and passes, as `evaluate.max_price.<shape>`, any it does not
   take; [`routing-snapshot-v1.md`](routing-snapshot-v1.md), "What Go
   evaluates"), a declared field whose JSON type pydantic would coerce, duplicate keys,
   non-ASCII tags, an `http_referer` without `app` that fails the strict
   ASCII URL rule, a model or models entry `canonical_router_model_id`
   rewrites, or a native-batch or partner idempotency key. G10's row
   read-back compares fingerprints live.
5. **Health rank and affinity.** Go answers the cold order, for a request
   naming a `cache_affinity_key` as for any other. Python's order for such
   a request is `routing_state.rank` over a session table
   (`ROUTING_STATE._sessions`: key hash, `body.model`, region, key) that
   lives in each Python process's memory, is seeded only by that
   process's settle of a request with a discounted cache hit (or
   `cache_affinity_explicit`), expires after 600 s and is never stored: no
   Spanner row, no snapshot field, no shared cache. Go cannot read it, and
   another Python instance answers the cold order. Python's own
   `gateway.authorize_affinity` line, read over a sample of production
   authorizes in all four GCP regions, found the session table almost
   never warm across Cloud Run instances: cold (a key, no session)
   66.6%, not consulted (no key, or a `provider.order`) 33.3%, warm with the
   remembered endpoint already first (the same answer) 0.16%, and warm with
   an endpoint promoted 0%. So the edge decides an affinity-keyed request
   in the cold order exactly as it decides any other cohort request, every
   gate the same. The cold order is Python's own answer with no session,
   byte for byte (§10.1's affinity cases), so the only behaviour change is
   for the rare warm session: a request Python would have sent first to the
   remembered endpoint goes to the cold order's first, a prompt cache miss,
   never a wrong answer, since any Python instance without the session
   answers it the same. The full shadow compares these requests like any
   other (§11): a Python 200 that is Go's decision re-ranked for a
   remembered endpoint is a `differ` whose field is `differ.affinity_warm`,
   and counts against the I2 agree bar like any differ. The other way out,
   moving the session table to shared storage written by settle and read
   by both, changes Python's own routing and is a design of its own; it is
   not taken. (G13 passed these requests after the compose,
   `body.cache_affinity`, and measured them apart; that gate is gone.)
6. **Broadcast and BYOK.** Any broadcast destination pointer for the
   workspace passes; otherwise `broadcast_destinations` is `[]`. BYOK
   presence comes from entity ids alone; any BYOK candidate passes.
7. **Stage D.** Streams stay out. The reason comes from the edge policy's
   live Stage D settings and the boot's `declares_usage_heartbeat`. Any
   candidate whose model is in `ESTIMATED_USAGE_SNAPSHOT_MODELS`
   (`stage_d.py:31-34`, three ids) passes; Go hardcodes the three, P1's
   header carries Python's set, and a Go test holds the two equal.
8. **Accepted digests.** From P2's signed edge policy (the resolver's set
   union the break-glass override, `gateway.py:493-517`), maximum age
   60 s, stale passes. A boot is accepted iff its signature verified (E1),
   `body.api_key_lookup_hash` equals the resolved key's lookup hash, and its
   image digest is in the set (`gateway_boot.py:117-147`).
9. **Signing the policy.** With the routing-snapshot key, under a distinct
   manifest `typ` (`tr-edge-policy-v1`) and body `kind`
   (`tr-edge-policy`). Each verifier refuses the other's `typ`.
10. **Decide table.** `tr_fastpath_edge_decide(workspace_id, cloud,
    region)`; cloud is the edge plane's (`gcp`); region is
    `choose_region(body.region)`. Each node copies it every 5 s; a copy
    older than three intervals is all off. `tr_fastpath_workspace` stays the
    one switch: decide only chooses who decides, and `fastpathctl disable`
    does not touch decide rows.
11. **Python's pilot set gates too.** Decide only if the policy says
    `fastpath_pilot_enabled`, the workspace is in
    `fastpath_pilot_workspaces`, the edge's region is in
    `fastpath_pilot_regions`, and `records_durable`. Initial decide rows are
    us-central1 only; `rollout.sh` must render `settle_outbox_enabled` the
    same in every region before any other region gets a row.
12. **Busy is a pass, and the budgets fit the enclave's timeout.** `Busy`
    or an owner timeout passes, never a 503. The decide budget, 1.5 s from
    the request's arrival at the edge, is the deadline of the context
    `FrontDoor.Authorize` gets, so it cuts each owner's `OwnerWait` short;
    past it the request passes (`budget.spent`), and a budget already spent
    before the admit (a slow boot read) asks no owner. Once admitted, the
    insert has its own 1.5 s and then at most one read-back of 0.5 s, which
    the store makes itself after an `AlreadyExists` or an error that proves
    nothing (§8.4); the caller never reads back again. A refund runs
    asynchronously with its own 1 s and never delays the pass (a refund not
    sent ends with the lease, as Python's does). Worst case: an answer
    3.5 s after arrival (1.5 + 1.5 + 0.5: an outcome not known, read back);
    a pass forwarded 3.5 s after arrival (an `AlreadyExists` read back after
    a full insert). Everything after the decision runs detached from the
    request's context: an enclave that hangs up neither cancels an admit,
    which would leave its hold behind, nor turns a commit into `Canceled`;
    these budgets alone bound it. The
    enclave allows 25 s for response headers per attempt
    (`ResponseHeaderTimeout`, quill-cloud-proxy
    `enclave-go/internal/trustedrouter/http_client_direct.go:37`) and 28 s
    for three attempts (`authorization_retry.go:22-28`,
    `spendlease.ReserveBudget`). Python spends at most its 20 s Spanner
    budget and keeps 5 s for the rest (`gateway.py:353-356`), so the worst
    forwarded pass, 3.5 s plus Python's 20 s, leaves 1.5 s of the 25 s
    rather than Python's 5 s. Python's 20 s is a wall-clock Spanner
    deadline set when `_authorize_gateway_sync` starts (`spanner_rpc_budget`,
    `storage_gcp_io.py:146-166`, applied at `gateway.py:871-873`); it
    excludes threadpool queueing before that and work after the last RPC,
    such as Python's own front-door call (up to 1.5 s,
    `fastpath_front_door_timeout_seconds`, `config.py:1046`), so a rare
    forwarded pass can still exceed 25 s. That is the tightest Go may go:
    G11 fails a test if any budget here grows, and G12 alerts on forwarded
    passes that spent more than 1 s at the edge and on any forwarded pass
    past 25 s in all. The 1 s at the edge runs from the request's arrival,
    so it includes the body's read and the boot check (which on a cache
    miss reads the boot from Spanner for up to `BootWait`, 2 s) as well as the decision and the
    admission; each pass past it is counted `at_edge` and again under the
    longest of those four phases (`at_edge.body`, `at_edge.boot`,
    `at_edge.decide`, `at_edge.admit`). The body comes from the caller
    through the load balancer, so its read waits on them: a pass slow only
    by that read (its longest phase, with what followed the read no more
    than 1 s) is counted but alerts only beside another `at_edge.body`
    pass on the node within ten periods (`SlowBodyPeriods`), the pattern
    of a congested node or a path that keeps stalling; one alone is taken
    for a stall outside the edge (2026-11-05: a 4.2 s authorize from a
    europe-west4 enclave, while the node, at about 2% CPU, answered a
    us-central1 caller in 0.18 s). The boot phase (`at_edge.boot`)
    measures from the end of the body's read to the end of the boot check
    (`read` to `checked` in `fastpath/internal/edge/edge.go:468-496`,
    `{SlowPhaseBoot, m.read, m.checked}` in
    `fastpath/internal/edge/decide_path.go:431-442`), which includes the
    path check, boot header parsing, the boot cache lookup under `e.mu`,
    the Ed25519 signature check, any scheduling or GC delay, and, on a
    cache miss, the Spanner read (`verdictOf` and `boot` in
    `fastpath/internal/edge/edge.go:693-751`; `ReadBoot` in
    `fastpath/internal/store/boot.go:48-55`), so even a cache hit can
    qualify. A pass slow only by that phase (its longest phase, with its
    time outside that phase no more than 1 s; `ownSlow` in
    `fastpath/internal/edge/decide_path.go:450-459`) is counted but alerts
    only beside another `at_edge.boot` pass on the same node within ten
    periods (`SlowBootPeriods`). A slow `at_edge.boot` pass is most likely
    the Spanner read on a miss, not always; the pass goes to Python
    (`boot.unread` once a miss runs out `BootWait`), so nothing is
    admitted unchecked. Both ten-period windows (`bodySlow` and `bootSlow`
    in `fastpath/internal/edge/decide_path.go:299-302`) are per node, and
    body and boot passes do not pair: slow passes on different nodes do
    not pair with each other (for example, one slow boot pass on each of
    two nodes shows only in the decide lines and `fastpathwatch edge`),
    though any one node with two of its own within ten periods still
    pages. On
    2026-12-15, one node's Spanner connection stalled about 2 s: its boot
    read ran out `BootWait`, two inserts ran out their deadline and its
    switch read timed out in the same seconds, while the other node was
    normal. Lone ones of either phase at least ten periods apart never
    alert, however often they recur (for each phase separately on a node,
    at most six an hour on average over a sustained run, and up to seven
    in a rolling hour, at the one-minute period; events 9 minutes
    and 1 second apart can occupy periods ten apart and fail to pair); the
    decide lines and `fastpathwatch edge` show them. A recurring single-node fault whose
    slow boot reads come ten or more periods apart pages nothing through
    this alert (the positive boot cache lasts ten minutes, `BootTTL` in
    `fastpath/internal/edge/edge.go:225-227`, so that cadence is
    plausible), and shows in the decide lines and `fastpathwatch edge`.
    Every other slow pass (including a body or boot pass whose time
    outside that phase exceeded 1 s, any `at_edge.decide` or
    `at_edge.admit` pass, and any `in_all` pass) alerts at once.
13. **Response encoding.** Identity-encoded JSON, `Content-Type:
    application/json`, `Content-Length`, and the bytes FastAPI's pydantic-core
    fast path writes for the 200 (§6): insertion order, raw UTF-8,
    pydantic-core's float format. Error bodies (the 503) are Starlette's
    `JSONResponse`, `json.dumps`. Python's GZip middleware (`middleware.py:132`,
    `minimum_size=1_000`) compresses only for a caller that accepts gzip;
    Go never compresses. The edge's own answers carry only `Content-Type`,
    `Content-Length` and, on the 503, `Retry-After`: none of the headers
    Python's middleware adds to its responses (`X-TrustedRouter-Request-Id`,
    `Strict-Transport-Security` and the rest, `middleware.py`). The enclave
    reads none of them. What is lost is the request id: an authorize the
    edge answers has no Python request id to correlate with Python's logs;
    its authorization id (in the body and both rows) is the handle instead.
14. **Per-key in-flight limit** at the edge, from the policy's
    `gateway_authorize_max_in_flight_per_key`; over the limit passes. Go
    never learns "exhausted" from `Busy`. Python's gate counts the same
    authorizes against the same policy limit (`gateway.py`
    `authorize_gateway`, `_AUTHORIZE_ADMISSION`,
    `services/keyed_admission.py` `KeyedConcurrencyAdmission`;
    `TR_GATEWAY_AUTHORIZE_MAX_IN_FLIGHT_PER_KEY`, 12 by default in
    `config.py`, published in the edge policy), except that only Python
    narrows its limit to 2 under reserve pressure (Go's limit stays at
    `gateway_authorize_max_in_flight_per_key` and does not narrow): a dict
    in one Python process's memory, keyed by the request's
    `api_key_lookup_hash` (or `api_key_hash`), taken before the body is
    read and given back when the authorize returns, so it counts authorizes
    being decided, never generations until settle (settle has its own gate
    of 16). Past it Python answers 429 `rate_limited`, `Retry-After: 1`,
    with "Too many concurrent requests for this API key" at the policy's
    limit, or "Too many concurrent reserves for this API key" when
    `reserve_under_pressure` (`workspace_billing_gate.py`) narrows Python's
    limit to 2 while a reserve of the key runs around its workspace queue.
    Nothing is shared between processes: the `trusted-router` service runs
    8 warm instances in each primary region (up to 12 per revision by
    default in `scripts/deploy/_lib.sh`, whose first default of 12 is set
    before its later fallback of 20 and wins), each with its own count,
    so Python alone already serves up to 12 x its instances of one key at
    once, and which request it refuses depends on the instance the load
    balancer picks. Narrowing under reserve pressure does not cap already
    admitted work at 2 x its instances: `KeyedConcurrencyAdmission.try_acquire`
    (`services/keyed_admission.py`) checks new acquisitions only, so
    narrowing stops new admissions of the key once two of its authorizes are
    in flight in that process, while those already admitted run on. The edge's
    count is the same per edge process (`inflight.go`, held from the
    pipeline's admit to the answer or the pass), against the policy limit
    without narrowing, so a deciding edge adds at most 12 per edge node to
    that bound (by default) and never answers more than 12 of a key at once
    on a node. The gate is a worker bulkhead, not a spend or abuse control: what
    Go answers is held by the front door's reservation of the estimate
    (`Busy` passes, and Python answers 402), and key caps and windows are
    the pipeline's gates (§3) or pass. The full shadow compares Python's
    429 of this gate with Go's own gate, not with the pipeline: an
    agreement when Go's gate passed the request too, unchecked when Go held
    no slot for it (§11).
15. **One clock.** One edge clock reading per request is the price instant,
    the authorization's `created_at` and the base of `expires_at`. An
    instant outside the snapshot's window passes. The reservation's
    `created_at` is the commit's timestamp, no reading (§5, §8.4).
16. **Imports.** `gwauth` may import `routingsnapshot`; the import rule
    (`routingsnapshot/rules_test.go:138`, `TestOnlyTheEdgeImportsTheEvaluator`)
    widens to the edge and `gwauth` only.
17. **Revocation lag is bounded, not zero.** Python reads the key, the
    workspace and the boot strongly on every request; Go reads them from
    caches. The bound: a disabled, expired or rescoped key, a paused or
    abuse-latched workspace, or a debt mark is honoured within 15 s (the
    facts' maximum age); a digest withdrawn from the accepted set within
    60 s, the same as Python's own resolver
    (`stage_d_policy_refresh_seconds`, 60, `config.py:1049`), because P2
    signs only right after a successful background refresh of the resolver
    (§4), so a body's set is current at `issued_at` and the edge holds it at
    most until `not_after`. A release-host outage therefore turns Go's
    deciding off after 60 s (availability only). Eviction is sooner when Python answers
    the key a 401, 402 or 403, or the workspace a pause 503, on any request
    the edge passes. The cohort is pilot workspaces only, and the operator's
    immediate lever is `fastpathctl decide-off-all`: a node whose reads
    succeed sees the change within 10 s of the commit, up to 5 s until its
    next read and the read's 5 s budget (`DecideEvery`, `decideCopy.run`);
    a node whose read fails keeps the copy it held, and decides nothing
    (`cache.decide`) once that copy is 15 s old, measured from the start
    of its last successful read (`DecideView.gate`). Before I2,
    `docs/runbooks/fastpath-turn-off.md`
    (G2's paragraph) makes `fastpathctl decide off` the first step of any
    abuse pause or key revocation for a decided workspace. A revocation feed
    (a change stream or a Python-published epoch) is E4's, with capped keys.
18. **Timing.** Every Python 200 ends `data` with `timing`
    (`@timed_gateway_async`, `gateway.py:573`; `gateway_timing.py:257-279`;
    required by `GatewayAuthorizeData`, `schemas.py:365`). Go emits the same
    six keys in the same order with its own integer milliseconds and RPC
    count (§6). The comparator checks the keys and their order and ignores
    the values.
19. **Internal models.** A request naming `trustedrouter/monitor` or an
    `internal_only` model in `model` or `models` passes: Python answers a
    key other than the monitor or probe key 403 (`gateway.py:1008`,
    `internal_model_access.py:31-48`). Go passes on the union of two sets:
    the edge policy's `internal_models` (§4, from the live catalog) and
    Go's hardcoded set (`trustedrouter/monitor`,
    `trustedrouter/fortanix-test` today). Python and Go deploy separately, so a Python release that adds
    an internal model reaches the snapshot before any new Go binary; the
    policy carries it within one refresh, and a stale policy already passes
    everything. The routing snapshot is published and polled live, so its
    v1 shape stays as it is. P1's header carries Python's set
    (`MONITOR_MODEL_ID` and every `internal_only` model,
    `catalog_registry.py:1867-1883`); a Go test holds the hardcoded set
    equal to it, so the fallback stays current too.

## 3. The cohort

A request is decided by Go only if every line holds. Each failing line has
a pass reason, `group.reason`, which the shadow and the watch count. A
golden pass case trips exactly one reason, so the order below only fixes
which reason a request tripping several is counted under.

The pipeline (`fastpath/internal/edge/decide.go`, G10) checks in this
order:

1. The request is a POST to exactly an authorize path, as E1 (`r.URL.Path`,
   decoded) and Python (`request.url.path`) both read it: a path the client
   escaped passes (`request.path`). Decide is built only for a request the
   edge authenticated and read, with `RequestOf`.
2. The boot (the edge reads nothing else of a request whose boot fails, and
   with no boot header it has not read the body).
3. The request (§3 "Request").
4. The policy and snapshot caches, then the policy's gates that need no
   key (`policy.pilot_off`, `policy.not_pilot_workspace` for an empty
   pilot set, `policy.pilot_region`), so a request outside the pilot never
   reads or fills the key cache.
5. The key's cache entry (`cache.key`), the key's facts (`key.*`, expiry at
   the request's instant) and the workspace entity's (`workspace.*`), then
   the workspace's credit entry (`cache.workspace`), the credit rows'
   reasons, the broadcast pointer, `Usable()`, and the merged tags.
6. The rest of the policy, the evaluation (the requested models first for
   `candidates.private_proxy` and `candidates.estimated_usage`), the
   identity, the compose.
7. The decide row last (`cache.decide`, `decide.off`; with no row of the
   workspace's own, the wildcard row's,
   [`fast-admission-widening.md`](fast-admission-widening.md) §6.1), then
   beside it the node's copy of the switch (`workspace.not_enabled`, the
   front door's own copy; added by the widening, §6.1).

The decide row is checked after everything else so the shadow can compare
a complete decision for a workspace that does not yet decide: `Decide`
returns it in `Decided.Shadow` with `decide.off` or `cache.decide` as the
pass. Only `Decided.Admit()` hands out a decision to admit, and only when
nothing passed; G11 admits only through it.

A body naming a `cache_affinity_key` has no gate of its own (§1 item 5):
it is decided in the cold order like any other (`Request.CacheAffinity`
and `Decision.Affinity` mark it, so the shadow can name a warm re-rank;
the key itself is excluded from the dump, the fingerprint and the 200, as
the schema excludes it).

**Request** (no I/O, G5):

| Reason | Passes when |
|---|---|
| `body.content_type` | not exactly one `Content-Type` whose media type is `application/json`, optionally with `charset=utf-8`; a missing header fails FastAPI's `strict_content_type`, which the app's `RequestValidationError` handler answers 400 `bad_request` (`main.py:632-639`) |
| `body.unparseable` | not one JSON object; not UTF-8, or a UTF-8 BOM (Python's `json.loads` accepts one); nesting deeper than 128 (Python's decoder or validation recursion is a 400); an integer literal over 4,000 digits (Python refuses over 4,300, a 400); over 4 MiB (Python's `max_request_body_bytes`, `config.py:1353`, a 413; the edge reads up to its own 16 MiB `maxBody`, `edge.go:58`) |
| `body.duplicate_key` | any object with a repeated key, at any depth |
| `body.float` | any number with a fraction or exponent, at any depth, but `provider.max_price` itself or the value of one of its members, which the evaluator reads (a float inside a limit's list or object still passes here) |
| `body.lax_type` | a declared field whose JSON type is not the schema's exact type (`"5"` for an int, `1` for a bool, a non-list for a list) |
| `body.strip_ambiguous` | a declared string (or list-of-strings entry) with any byte outside printable ASCII, where Python's and Go's whitespace could differ (`input_modalities` is a `Literal` list and is not stripped: `" text"` is a validation error, a 400, so `body.refused`) |
| `body.dict_key_strip` | a top-level key of `provider`, `trace`, `metadata` or `tags` that `str_strip_whitespace` would change (leading or trailing whitespace) or that has a byte outside printable ASCII. Pydantic strips those keys, last value winning on a collision (§7); Go passes rather than reproduce it |
| `body.refused` | anything the schema or `_gateway_authorize_body` refuses (Go never answers what Python would refuse; every validation error is a 400 through `main.py:632-639`) |
| `body.api_key_hash` | `api_key_hash` present (the lookup hash alone identifies the key in the cohort) |
| `body.stream` | `stream` true, while the edge policy carries no `fastpath_edge_streams` ([`fast-admission-streams.md`](fast-admission-streams.md) sections 5.4 and 8.4: the stream goes on past this table all the same and, reaching no other gate, is composed for the shadow with `body.stream` its decision gate; any gate it reaches passes it as `body.stream`, but `body.api_key_hash`, the one reason before it). With the member a stream goes on to the stream gates, after the candidates: `stream.stage_d:<reason>` (the `stream.stage_d` prefix and Stage D's reason) when `_stage_d_eligibility_reason` is not `ok`, `stream.undeclared` when its boot declared no heartbeats, `stream.hold` when its reservation is not its estimate (with the policy's `fastpath_stream_ceiling`, only when it is above it: one below is admitted with its estimate as its ceiling, [`fast-admission-streams.md`](fast-admission-streams.md) section 12.4); an `async-v1` stream for a workspace outside async admission goes on as any other, its async members composed, and one inside admission passes as `policy.async_admission` ([`fast-admission-streams.md`](fast-admission-streams.md) section 8.5.1) |
| `body.service_tier` | `service_tier` present |
| `body.priced_extra` | `additional_cost_reservation_microdollars` nonzero, `inference_receipt` true, `video_resolution`, `speech_input_characters` or `transcription_duration_ms` present |
| `body.canonical_model` | `model` or a `models` entry not identity under `canonical_router_model_id` (`model_aliases.py:70-80`, applied by the schema at `schemas.py:440`) |
| `body.custom_model` | a custom or user-provided model in `model` or `models` |
| `body.internal_model` | `model` or a `models` entry, stripped, is in the policy's `internal_models` or Go's hardcoded set (decision 19) |
| `body.tags` | a tag key or value outside printable ASCII |
| `body.referer` | `http_referer` with no `app` that fails the strict ASCII URL rule (§7) |
| `body.evaluator_input` | anything `routing-snapshot-v1.md` "What Go evaluates" sends to Python (`shadow.go:927`, `requestOf`) |
| `header.idempotency_key` | an idempotency key (body or header) over 256 characters after strip, or with a native-batch or partner prefix; an `Idempotency-Key` header sent more than once (Starlette reads the first) or with a byte outside 0x20 to 0x7E (Starlette decodes latin-1 and `str.strip` strips Unicode whitespace) |
| `header.settlement_async` | `X-TR-Settlement-Mode` present (`gateway.py:3179-3180`); G15 decides exactly one `async-v1` instead ([`fast-admission-e2-g15-async.md`](fast-admission-e2-g15-async.md)) |
| `header.video_providers` | `X-Quill-Video-Allowed-Providers` present |

**Caches:** `cache.policy`, `cache.snapshot`, `cache.key`,
`cache.workspace`, `cache.decide` (cold or past its maximum age). The key
and workspace entries are read through `gwstate.Cache.Lookup` at the
request's one clock reading (its monotonic reading kept), and the request
is decided only if the read is `Usable()`; the expiry is `KeyFacts.At` of
that reading.

**Key and workspace facts** (G3, G7): `key.<reason>` for an ineligible key
(§8.1 reasons; `key.shape` for a stored key Go does not read exactly, such
as a `usage_shard_count` outside 1 to 64, which Python's shard-count
re-validation would refuse), `workspace.missing` (no workspace row:
Python's 403, `gateway.py:971-972`), `workspace.paused` (any pause cause on
the entity or a credit row: `WorkspaceFacts.PauseCauses`, or
`store.CreditState.Paused` or its `RefusedPaused`), `workspace.in_debt`
(`InDebt` or `RefusedInDebt`), `workspace.tier` (`Latched`, or
`RefusedTier`: below the grant's tier, which the grant would refuse
anyway), `workspace.credit_rows` (the credit rows are not shards 0 to n-1,
which a grant refuses), `workspace.refused` (any other refusal of the
rows; none today), `workspace.federated`, `workspace.deleted`,
`workspace.shape` (a workspace body Go does not read exactly, or one
naming another workspace than the key), `workspace.broadcast` (any
destination pointer), `tags.merged_invalid` (the merged tag map fails
`validate_tags`, or the key's stored tags are unusable: §6).

**Policy and decide** (G8, G2): `policy.pilot_off`,
`policy.not_pilot_workspace`, `policy.pilot_region`,
`policy.records_not_durable`, `policy.async_settle_shadow` (workspace in
`async_settle_shadow_workspaces`, which both of Python's async hooks
require, `gateway.py:2985-3000`), `policy.monitor_key`,
`policy.lookup_hash_mismatch`, `policy.digest_not_accepted`,
`policy.regions_mismatch` (the policy's regions disagree with the
snapshot's `settings`), `decide.off`, `workspace.not_enabled` (a decision
gate after the decide row: the node's copy of the switch does not enable
the workspace, which the front door would answer `Off`;
`fast-admission-widening.md` §6.1).

**Evaluation:** `evaluate.<outcome>` for any result but `Answered`:
`evaluate.refused` for an evaluator refusal (Python refuses it too) and
`evaluate.pass` for any other evaluator pass (a
provider preference or snapshot input Go does not reproduce, such as
`provider.preferred_max_latency`; P1's goldens label
a refusal Go passes this way `evaluate.refused`, and either goes to
Python), the `provider.max_price` spellings the evaluator does not read,
each its own reason (`routingsnapshot/max_price.go`; Python answers some and
refuses the rest with a 400): `evaluate.max_price.not_object`,
`evaluate.max_price.option` (a member other than `prompt` and
`completion`), `evaluate.max_price.type` (a limit that is not a number: a
string, which Python reads, or a boolean, list or object),
`evaluate.max_price.negative`, `evaluate.max_price.exponent`,
`evaluate.max_price.digits` (more than nine digits before the point or six
after it), `evaluate.estimate_overflow` (the estimate
in microdollars is beyond int64: Python's leased path would write a value
the `INT64` columns cannot store, so Spanner refuses the commit; Go
passes), `candidates.byok`,
`candidates.estimated_usage`, `candidates.private_proxy` (the requested
model is a private proxy: Python's `response_model` would not be null),
`clock.window` (decision 15), `compose.refused` (`gwauth.Stage` refuses:
an id, region or inference location Go cannot write as Python would).
The requested models are checked for `candidates.private_proxy` and
`candidates.estimated_usage` before the evaluator runs (it passes a
private proxy's decision chain and a model its catalog lacks), and
the candidates' models again after it answers.

**Boot** (E1's check and decision 8, where Python answers without the
pilot): `boot.signature` (no `X-TR-Boot-Auth`, or one that does not parse
or verify, or more than one), `boot.unverified` (the boot row is not
verified), `boot.missing` (no boot row for the header's kid, whether the
row is gone or the kid was never registered: the edge sees the same miss),
`boot.unread` (the boot could not be read within the edge's `BootWait`,
E1's `Unread`). E1's `Unchecked` (a body past the edge's 16 MiB bound, or a
path outside printable ASCII, which `request.path` passes first) is
`body.unparseable`. `request.path`: not a POST to exactly an authorize
path, or a path the client escaped.

**Admission and insert:** `inflight.key`, `owner.off`, `owner.busy`,
`owner.invalid`, `owner.failed`, `owner.unreachable`, `budget.spent`,
`insert.scope_taken`, `insert.failed`.

This is Python's `pilot_reason` (`fastpath_frontdoor.py:379-426`) plus the
evaluator's exclusions, with every key cap, window, `budget_strict`,
`app_id`, federated key or workspace and the monitor key out.
[`fast-admission-e2-key-windows.md`](fast-admission-e2-key-windows.md)
(design) proposes bringing windowed keys without a lifetime cap or
`budget_strict` into the cohort, and
[`fast-admission-e2-strict-keys.md`](fast-admission-e2-strict-keys.md) a
`budget_strict` key with no limit at all, behind
`fastpath_pilot_strict_keys`.
[`fast-admission-e2-soft-caps.md`](fast-admission-e2-soft-caps.md) brings in
a key with a lifetime cap that is not strict, while it is far from its cap,
behind `fastpath_pilot_soft_caps`; its passes near the cap, beside the
node's own recent answers or on a doubtful read are `key_cap.near`,
`key_cap.busy`, `key_cap.untracked`, `key_cap.unread`, `key_cap.rows`,
`key_cap.config_drift` and `key_cap.overflow`.

## 4. Edge policy publication

Python publishes, signed, the live settings the edge must not guess. P2
builds it; G8 polls it.

**Route.** `GET /internal/fastpath/edge-policy` (and its `/v1` twin),
registered only when `TR_EDGE_POLICY_PUBLISH_ENABLED` is true (`rollout.sh`
renders it as a literal `false` until I1), on the surfaces the gateway
routes live on, authenticated by `require_internal_gateway`. Off, nothing
imports the publisher (a dormancy test checks it in a subprocess, as
`tests/test_routing_snapshot.py` does). `Cache-Control: no-store`. 503 with
`status` `signer-unavailable` when no usable key.

**Publication.** Exactly `{"v":1,"kind":"tr-edge-policy-publication","manifest":JWS,"body":B64}`,
compact JSON; `body` is the body's exact bytes in standard base64. The edge
hashes the decoded bytes and never re-encodes them. The publisher signs a
body at most once per `refresh_at` interval. A poll never waits on a
refresh or a signing: the first poll past `refresh_at` starts one
single-flight background job that calls `StageDPolicyResolver.refresh()`
(`stage_d_policy.py`: two HTTPS fetches per release URL within 5 s each
URL and a Sigstore bundle check, failed after 15 s, around the watermark,
so at most 30 s, Spanner session creation aside, and at most four a minute
on an instance the edge polls) and, if it succeeds, signs a new body whose
`issued_at` is
that instant. Every poll answers at once: the cached publication while
`now < not_after`, else 503 with `status` `digest-policy-unavailable`. A
failed refresh signs nothing new; the edge keeps its last copy until
`not_after` and then passes every request. With no release URL configured
there is nothing to refresh, and the set is the break-glass override alone,
as in Python. The expected side effect: an outage of the release host
(`trust.trustedrouter.com`, `config.py:1899`) turns Go's deciding off
after 60 s. That costs availability of the fast path only; Python decides
meanwhile.

**Body.** `json.dumps(obj, sort_keys=True, separators=(",", ":"),
ensure_ascii=True, allow_nan=False)`, printable ASCII, no trailing newline.
Integers only (no floats), every field present, `null` only where the
table says, sets as sorted lists.

| Field | Type | Value |
|---|---|---|
| `v` | int | `1` |
| `kind` | string | `"tr-edge-policy"` |
| `plane` | `{cloud, region}` | the publisher's plane, as the snapshot's `plane` |
| `issued_at` | int, Unix s | the publisher's clock |
| `not_after` | int | `issued_at + 60` |
| `refresh_at` | int | `issued_at + 15` |
| `accepted_image_digests` | sorted strings | `StageDPolicyResolver.accepted_image_digests()` union `stage_d_accepted_gcp_digests` (`gateway.py:493-517`), read right after a synchronous `resolver.refresh()` (below); empty with no resolver |
| `stage_d` | object | `eligibility_enabled`, `heartbeat_enabled`, `require_heartbeat_declaration` (bools), `pilot_workspaces` (sorted): the live Settings, field names as the snapshot's `settings.stage_d` |
| `records_durable` | bool | `settle_outbox_enabled` and the activity outbox present, exactly `gateway.py:1703-1706` |
| `fastpath_pilot_enabled` | bool | Settings |
| `fastpath_pilot_workspaces` | sorted strings | `fastpath_pilot_workspace_ids` |
| `fastpath_pilot_regions` | sorted strings | `fastpath_pilot_region_ids` |
| `gateway_authorize_max_in_flight_per_key` | int | Settings (`config.py:701`) |
| `monitor_lookup_hash` | string or null | `monitor_lookup_hash(settings)` |
| `async_settle_shadow_policy` | string | Settings |
| `async_settle_shadow_workspaces` | sorted strings | `async_settle_shadow_workspace_ids` |
| `configured_regions` | strings, configured order | `regions.configured_regions` |
| `primary_region` | string | Settings |
| `multi_region_enabled` | bool | Settings |
| `internal_models` | sorted strings | `MONITOR_MODEL_ID` and every `MODELS` entry with `internal_only`, from the serving process's catalog (`internal_model_access.requests_internal_model`'s rule) |
| `async_settle` | object | `admission_enabled` (`async_settle_admission_enabled`), `edge_decide` (`fastpath_edge_decide_async`), `ticket_authority` (the process's `app.state.async_settle` runtime, read when signing, has a signer, an epoch of at least 1 and a journal region), `typed_records` (the async-v1 authorize branch's `typed`): four bools, docs/design/fast-admission-e2-g15-async.md section 3.4. Optional to Go (G15a); Python publishes it from P5 |

The edge reads Stage D from the policy, not from the snapshot's
`settings.stage_d`, which is the compile instant's: the kill switch must
reach the edge within the policy's age. It passes when
`configured_regions`, `primary_region` or `multi_region_enabled` disagree
with what the held snapshot's `settings` imply (`regions`,
`primary_region`, `region_payload[].enabled`).

**Manifest.** A compact JWS as the snapshot's (`routing_snapshot_signing.py`):
header exactly `{"alg":"EdDSA","kid":KID,"typ":"tr-edge-policy-v1"}`,
purpose `routing-snapshot` (the key's own; the same pinned key, kid, issuer
`https://trustedrouter.com` and audience `tr-fastpath-edge`), claims exactly
`{v: 1, sha256, size, issued_at, not_after, plane, iss, aud}`, strict
non-negative integers. The verifier checks, in the snapshot verifier's
order: header, one accepted key of that kid, signature, the test key
refused outside test mode, claims canonical and equal to the signed
payload, `iss` and `aud` the key's, `aud` and `plane` the verifier's own,
`sha256` and `size` of the decoded body, the body's `v`, `kind`,
`issued_at`, `not_after` and `plane` equal to the claims', and `issued_at
<= now + 1` and `now < not_after` (the second of skew is the edge's, see
below; Python's own check is `issued_at <= now`). A snapshot verifier given a policy manifest refuses it
on `typ`, and the reverse; both directions are tests in P2 and G8.

**Edge behaviour.** Poll at `refresh_at` with an explicit 5 s request
timeout (G8); on failure back off from 2 s to 15 s; keep the last good copy until its `not_after`, then drop it (every
request passes with `cache.policy`). The URL must be on the edge upstream's
scheme and host, as the snapshot URL is. Each Cloud Run instance signs and
caches its own copy and polls are balanced across them, so a poll can
answer an older body than one already seen: the edge keeps the newest
`issued_at` and ignores a verified body issued at or before it. Any 503
(`compiling`, `digest-policy-unavailable`, `signer-unavailable`,
`policy-error`) keeps the copy held, its `Retry-After` honoured within 2 s
to 15 s. A 304, an unchanged body or an older one past `refresh_at` (the
instance answering still signing) is not a failure: the edge asks again
every 2 s, without backing off, which costs Python little (an instance
signs at most once per 15 s) and keeps the policy present. `issued_at` is the publisher's clock
floored to seconds, so the edge accepts a body issued up to 1 s ahead of
its own clock (`issued_at <= now + 1`); `not_after` is not stretched. The
edge reuses the snapshot's pinned key, kid and plane flags; a node polls
the policy only with `-edge-policy-url` set (`fastpath/internal/edge/policy.go`,
`routingsnapshot.VerifyEdgePolicy`).

**Golden files** (P2): `fastpath/testdata/edge_policy_v1.body.json` (exact
canonical bytes, no trailing newline, synthetic workspace ids and digests)
and `fastpath/testdata/edge_policy_v1.manifest.json`, shaped exactly like
`routing_snapshot_v3.manifest.json`: `{aud, generator, iss, jws, kid,
public_key_b64url, purpose, test_key: true}`, signed with the same test key
(`routing-snapshot-test-key-1`, derived in
`scripts/fastpath/routing_snapshot_vectors.py`), generated by
`scripts/fastpath/edge_policy_vectors.py`.

## 5. The two rows

Exactly what `_authorize_gateway_leased` writes (`storage_gcp.py:5018-5147`),
in one read-write transaction (Python tags it `tr_authorize_leased`,
`storage_gcp.py:5121`; Go tags it `tr_authorize_leased_edge`). Go writes
two `spanner.Insert` mutations; how each commit error maps to an outcome
is §8.4.

**`tr_reservation`** (`storage_gcp_counter_dml.py:680-685` columns,
`756-778` insert):

| Column | Value |
|---|---|
| `reservation_id` | hyphenated lowercase uuid4 |
| `workspace_id`, `key_hash` | the key's |
| `ws_shard`, `credit_shard`, `key_shard` | `0` (`UNSHARDED`) |
| `credit_reserved_micro`, `key_reserved_micro` | `0` |
| `hold_usage_type` | `"Credits"` |
| `authorization_id` | the authorization's |
| `idempotency_scope` | `f"{workspace_id}#{key_hash}#{sha256_hex(idempotency_key)}"` (`storage_gcp_keys.py:596-600`), never null in the cohort (a key is always presented or minted) |
| `idempotency_fingerprint` | §7 |
| `expires_at` | the clock reading plus 7200 s (`GATEWAY_RESERVATION_TTL_SECONDS`, `user_model_rules.py:17`). Python takes a second clock reading for it (`gateway.py:1668`), a few milliseconds after the authorization's `created_at`; Go uses its one reading (decision 15), P1 pins both of Python's to the case's instant, and G10 holds Python's at least Go's and at most the request's latency and a second later |
| `created_at` | the commit's timestamp: Python's `PENDING_COMMIT_TIMESTAMP()`, Go's `spanner.CommitTimestamp`, never a clock reading (§8.4). Nothing reads it: settle, the reaper and the retention sweeps key on the ids, `settled`, `expires_at` and `terminal_at`, and the operator's `verify_gateway_authorization.py` only prints it. The insert is the transaction's last touch of `tr_reservation`, as a commit-timestamp write must be |

`settled` takes its default (false); `actual_micro`, `settled_usage_type`,
`terminal_at` are null.

**`tr_gateway_authorization`** (`storage_gcp_request_records.py:148-209`):
`authorization_id`, `workspace_id`, `key_hash`, `reservation_id`,
`model_id` (the first candidate's model), `provider` (the first candidate's),
`usage_type` `"Credits"`, `estimated_microdollars`, `settled` false,
`created_at` the clock reading, `terminal_at` null, `payload` below, and
the 13 typed columns (`storage_gcp_request_records.py:39-53`) all null but
`idempotency_fingerprint`, `stage_d_boot_kid` and `invocation_nonce` (null
when the body sends none).

**The payload** is `json_body(GatewayAuthorization)` (`storage_codec.py:25-37`):
`json.dumps(asdict, sort_keys=True, separators=(",", ":"))`, ASCII, with a
field dropped when it is `None` and its default is `None`, or `[]`/`{}`
with a list/dict default factory. Fields with a non-`None` default are
always written. For the cohort (`storage_models.py:887-990`), every key:

| Key | Value |
|---|---|
| `id` | `"gwa-" + uuid4().hex` (`gateway.py:2817-2819`) |
| `workspace_id`, `key_hash` | the key's |
| `model_id`, `provider`, `endpoint_id` | the first candidate's |
| `usage_type` | `"Credits"` |
| `estimated_microdollars` | the model estimate, the spend ceiling: the largest candidate's price of `estimated_input_tokens` prompt tokens plus the whole `output_estimate`. The credit reservation is a second figure, the same price at `min(output_estimate, HOLD_OUTPUT_TOKENS)` output tokens: see "The two figures" below |
| `credit_reservation_id` | the reservation id |
| `settled` | `false` |
| `created_at` | the clock reading, `isoformat()` with `+00:00` as `Z`: no fraction when the microseconds are 0, else six digits |
| `requested_model_id` | `body.model` (identity-canonical, stripped) |
| `candidate_model_ids`, `candidate_endpoint_ids` | in candidate order |
| `region` | `choose_region(body.region)` |
| `idempotency_key` | presented (stripped) or minted |
| `idempotency_fingerprint` | §7 |
| `tags` | the merged map (§6), dropped when empty |
| `app_id`, `app_owner_user_id`, `custom_model_owner_user_id` | `""` |
| `app_markup_basis_points`, `receipt_fee_basis_points`, `custom_model_markup_basis_points`, `additional_cost_reservation_microdollars` | `0` |
| `native_batch_eligible` | `false` |
| `settlement` | `"local"` |
| `stage_d_reason` | §6 |
| `stage_d_prompt_tokens` | `estimated_input_tokens` (1 when omitted) |
| `stage_d_max_output_tokens` | `max_tokens`, else `max_completion_tokens`, else `max_output_tokens`, else 512 |
| `stage_d_boot_kid` | the boot's kid |
| `candidate_tariffs` | on a row without a `pricing_snapshot`: twelve digits of the digest of each candidate's price at the clock reading, in candidate order (`stage_d.tariffs`), by which a release that no longer sells a route settles at its own price |
| `invocation_nonce` | when the body sends one |
| `fastpath_envelope` | `Authorized.Envelope` |
| `fastpath_end_of_life` | `Authorized.EndOfLife` truncated to microseconds and written with its own UTC offset, exactly what Python's `_parse_time` and `isoformat` make of Go's JSON for that value today (`fastpath_frontdoor.py:359-376`): `+00:00` becomes `Z`, any other offset stays `±HH:MM`; no fraction when the microseconds are 0 |

**The two figures.** An authorization carries an estimate and a
reservation (`authorize_candidates.hold_output_tokens`,
`CandidateOutcome.model_estimate` and `model_reservation`;
`routingsnapshot.Result.ModelEstimate` and `Result.Reservation`). The
estimate is the spend ceiling: the priciest candidate's price of the prompt
and the client's whole output budget. The reservation is the credit hold:
the same price at `min(budget, HOLD_OUTPUT_TOKENS)` output tokens,
`HOLD_OUTPUT_TOKENS` being 16,384 in Python and in the evaluator's
`HoldOutputTokens`. They are equal for user-provided models, partner
billing, videos (whose settle is held to the ceiling), and whenever the
budget is at most 16,384; a stream is no exception (see "Streams" below). Every
reader of either, and which it reads:

| Reader | Figure |
|---|---|
| Workspace credit admission against the available balance (`reserve_credit`, `reserve_credit_with_pause`, `credit_exhaustion_precheck`, the memory and Postgres `reserve`), the typed credit counters' `reserved`, the reservation row's `credit_reserved_micro`, and its release at settle, refund and reap (`storage_gcp_counter_dml`, `storage_gcp_authorize` settle; the outbox resolves the reservation by id and releases the recorded hold) | reservation |
| Key admission: the lifetime cap, the spend windows and the strict windows (`reserve_key`, `reserve_strict_key`, `key_window_limit_decision`, `key_lifetime_cap_precheck`, the memory and Postgres `reserve_key_limit`), the key counters' reserved and the reservation row's `key_reserved_micro`, released at settle, refund and reap as recorded | estimate: a key cap is a promise to the key's owner that outstanding spend ceilings count against it (docs/routing-controls-20260927.md, "Strict spending"); the key counter carries what it admitted, so its release is the recorded hold, symmetric as before. The edge has no key gate: a capped, windowed or strict key passes to Python (`key.key_cap`, `key.key_window`, `key.key_window_alert`, `key.budget_strict`) |
| The fast path's lease: `_fastpath_admission` and the edge's admit (`frontdoor.AuthorizeOf.Estimate`, the owner's `Admission.Estimate`, the hold row's `Estimate`, the signed envelope), the drain's raise (`max(charge - hold, 0)`), the owner's and the record's bound on a heartbeat's running charge, and the Go reaper's cap on an abandoned hold's charge | reservation. The owner accepts no heartbeat whose running charge passes the hold, so a stream admitted under a lease would be cut at the reservation: both front doors lease a stream only while its reservation is its estimate (Python `fastpath_frontdoor` and the edge's `streamGate`, reason `stream.hold`), until an admission carries the ceiling beside the hold; an abandoned hold is charged its last accepted snapshot, at most the reservation (Python's snapshot reaper charges the recorded running charge and releases the recorded hold) |
| The insufficient-credits 402 and its `billing.insufficient_credits` line (`reserved_microdollars`, beside the estimate) | reservation |
| The authorization row's `estimated_microdollars` (Python and `gwauth.AuthorizationRow`; `storage_gcp_request_records` readback), the payload's `estimated_microdollars`, the 200's `estimated_cost` and `estimated_cost_microdollars` (Python and `gwauth/response.go`, so the shadow's byte comparison of the 200 and of the rows is unchanged; the shadow compares no reservation, the goldens' `reservation_microdollars` does), the replay of a stored authorization, the fast path settle's full-record money metadata (`fastpath_settle`), and the `billing.authorize_contention` and `authorize_conflict_after_escrow` diagnostics | estimate |
| Stage D: the gateway's `cap_micro` (`_gateway_stage_d_payload`), the heartbeat's `cap_micro` and its `usage_exceeds_cap` refusal (`storage_gcp_stage_d._cap_micro`), which cut a stream whose running charge passes it | estimate |
| A video's settle ceiling (`Video token cost exceeds the authorized reservation`), a user-provided model's settle cap, the Polyphemus mixed-rollout clamp, the Fetch fee check, the token-billed transcription and speech ceilings, and the `billing.settlement_exceeded_reservation` log | estimate (equal to the reservation for every one of these but the log) |
| The fixed-quote transcription and speech checks | `additional_cost_reservation_microdollars`, the frozen quote, neither figure (it can differ from both: a quote with app markup) |
| The deferred (federated) outstanding counter on the Postgres plane, incremented by the row value and released by it at settle, refund and reap | estimate (conservative; no row carries the reservation). The in-memory store increments its counter and has no matching adjustment, which predates this change |
| Counter reconciliation and resharding (`storage_gcp_counter_reconcile`) | the recorded holds, old full-estimate ones included |
| `stage_d_max_output_tokens` and the token ceiling `_usage_exceeds_authorized_tokens` | the whole budget, as before |

A catalog text route's settle is capped at neither figure (the video,
user-provided and Polyphemus settles above are held to the estimate), and
nothing in authorize bounds the actual charge: cache-creation premiums,
provider-reported counts above the budget and a price tier the prompt
estimate missed all settle in full, so an exact prompt with an output
within the budget can still settle above the estimate. An in-flight
request's uncovered cost is `max(0, actual - reservation)`, with no bound
of its own. What the split changes is bounded: against a single hold at
the estimate it was `max(0, actual - estimate)`, so the split raises the
uncovered cost of a request by at most the estimate minus the reservation,
whatever makes up the charge. The reservation is not in the 200 body or on the authorization row;
the goldens (§10.1) record it as `reservation_microdollars` from what the
front door was asked.

**Streams.** Since 2026-11-05 a stream takes the same bounded reservation
as any catalog request, in `finish_candidates` and in the evaluator alike.
Every plane has run the Stage D reader that cuts a stream at the estimate
(`storage_gcp_stage_d._cap_micro`), never at `credit_reserved_micro`, since
#2065; Stage D's `cap_micro` stays the estimate. Until then a stream held
its whole budget's price: a client streaming with a large `max_tokens`
against a small balance held about twenty times what each stream cost, was
refused 402s on a balance that covered dozens of its streams, and its
authorizes, refunds and refusals queued on the workspace's credit row
(`docs/incidents/2026-11-05-stream-hold-convoy.md`). A lease still cuts a
stream at its hold, so a stream whose budget passes `HOLD_OUTPUT_TOKENS`
stays out of the lease cohort (`stream.hold`,
[`fast-admission-streams.md`](fast-admission-streams.md) §5.1 item 5)
until an admission carries the ceiling beside the hold.

Absent, because `None` with a `None` default: `key_reserved_microdollars`,
`custom_model_id`, `custom_model_revision`, `user_provided_model_id`,
`user_provided_model_revision`, `user_model_prompt_price_microdollars_per_m`,
`user_model_completion_price_microdollars_per_m`, `user_model_owner_user_id`,
`video_pricing_snapshot`, `expires_at`, `started_at`, `heartbeat_seq`,
`heartbeat_at`, `heartbeat_hash`, `selected_endpoint_id`,
`delivered_usage`, `pricing_snapshot`,
`finalization_outcome`, every `finalized_*` field, and `invocation_nonce`
and `gateway_request_id`, each when the body sends none.

**Schema copies** (G2): `fastpath/schema/fastpath.sql` gains verbatim
copies of production's `tr_gateway_authorization` (the `CREATE TABLE` at
`migrate_request_retention.sh:92-106` with the columns
`migrate_spend_lease.sh:97-138` adds, retired spend-lease columns included)
and `tr_reservation_by_idemp` (`migrate_typed_counters.sh:148-151`). Every
read Go makes of these rows is by primary key (§8.4, G10), so no other
index is copied. `fastpath/schema/schema_test.go` holds each copy equal to the production
script, as `TestCreditBalanceIsProductions` does. The row-deletion policy
is not copied.

## 6. The response

`_gateway_authorize_response` (`gateway.py:2923-3066`) as FastAPI 0.146
renders it. The route returns a `dict` and declares `-> dict[str, Any]`
(`gateway.py:2421-2427`); FastAPI infers that as the response model, and
with the default response class it takes its fast path: the dict is
validated by `TypeAdapter(dict[str, Any])` and written by its `dump_json`
in pydantic-core (`fastapi/routing.py` `serialize_response`,
`dump_json=True`; `fastapi/_compat/v2.py` `serialize_json`), not by
Starlette's `JSONResponse`. Checked against `json.dumps(content,
ensure_ascii=False, separators=(",", ":"))` on this content: the same
compact separators, the same insertion order (the `Any` validation keeps
the dict's order), the same raw UTF-8 for non-ASCII (`\u2028` and
`\u007f` raw), the same escapes (`\"`, `\\`, `\b`, `\f`, `\n`,
`\r`, `\t`, other controls as `\u00XX`), integers of any size as
digits, no trailing newline; only floats differ (below). The headers are
`content-type: application/json` and `content-length`. The 503 and every
other error go through the exception handlers' `JSONResponse` instead
(`json.dumps`, `ensure_ascii=False`, `allow_nan=False`). One object,
`{"data": {...}}`, with these keys in this order for the cohort:

1. `authorization_id`
2. `generation_id`: `"gen-" + uuid5(NAMESPACE_URL, "trustedrouter:" + authorization_id).hex` (`storage_models.py:1440-1448`)
3. `workspace_id`, `api_key_hash` (the key's `hash`)
4. `model`, `upstream_model`, `endpoint_id`, `provider`, `provider_name`,
   `inference_location`, then `wafer_zdr_required: true` only for a Wafer
   endpoint with ZDR (`gateway.py:5463-5468`): all the first candidate's
5. `requested_model`, `response_model` (`null`), `hide_public_metadata`
   (`false`)
6. `usage_type`, `limit_usage_type`: `"Credits"`
7. `estimated_cost` (`microdollars / 1e6` in pydantic-core's float format, `money.py:26-33`, `64-66`), `estimated_cost_microdollars`
8. `credit_reservation_id`
9. `byok_secret_ref`, `byok_encrypted_secret`, `byok_cache_key`,
   `byok_key_hint`, `byok_provider`: all `null` (`gateway.py:5471-5479`)
10. `content_storage_enabled` (`false`), `region`, `regions` (the
    snapshot's `settings.region_payload`, each object in Python's key
    order: `id`, `name`, `primary`, `enabled`, `api_base_url`,
    `control_plane_url`), `broadcast_destinations` (`[]`)
11. `idempotent_replay` (`false`), `additional_cost_reservation_microdollars`
    (`0`), `receipt_fee_basis_points` (`0`), `candidate_cost_reporting`
    (`false`: `billing_pricing_snapshot` is `None` for a row with no
    pricing snapshot), `request_metadata_version` (`1`),
    `native_batch_eligible` (`false`)
12. `stage_d`: `{"eligible": false, "reason": R}`
13. `tags`, `custom_model` (`null`)
14. `route_candidates`: per candidate, in order (`gateway.py:5438-5461`):
    `endpoint_id`, `model`, `upstream_model`, `provider`, `provider_name`,
    `inference_location`, optional `wafer_zdr_required`, `usage_type`, the
    five `byok_*` (`null`), `region`
15. `timing`: `total_ms`, `spanner_rpcs`, `key_lookup_ms`, `routing_ms`,
    `store_ms`, `post_commit_ms`, non-negative integers, in that order
    (`GatewayTiming.snapshot`, `gateway_timing.py:54-60`), appended last by
    the decorator. Go's values: `total_ms` from the request's arrival at the
    edge to the render; `spanner_rpcs` the Spanner RPCs this request issued
    (the commit, and the read-back if any); `key_lookup_ms` the cache
    lookups (0 on a hit); `routing_ms` the gate, evaluation and compose;
    `store_ms` the admit and the insert; `post_commit_ms` the commit to the
    render. Values are diagnostics: the comparator ignores them.

`inference_location` is the snapshot endpoint's `response.inference_location`
re-emitted in Python's literal key order (`provider_locations.py:419-429`):
`advertised_regions`, `advertised_region_scope`, `catalog_updated_at`,
`provider_declared_locations`, `provider_declaration_reviewed_on`,
`serving_region`, `serving_region_status`, `region_pinning_enforced`,
`documentation_url`. The snapshot body is sorted, so the order is Go's to
restore; P1's goldens catch drift.

**`tags`** is `merge_tags(key.tags, body.tags)` (`request_tags.py:65-82`,
called at `gateway.py:998-1001`): the key's stored tags in stored order,
then the request's in body order, a request key overwriting in place (a
Python dict update keeps the first position). Go runs `validate_tags` over
the merged map exactly and passes with `tags.merged_invalid` on any
failure, which Python answers 400 `invalid_tags`: more than 50 entries; a
key outside 1 to 128 characters or with a reserved prefix (`aws:`,
`trustedrouter:`, case-folded); a value over 256 characters; a character
outside letters, digits, space and `+-=._:/@` (Go accepts only their ASCII
members and passes on anything else); more than 4096 bytes as
`json.dumps(merged, ensure_ascii=False, separators=(",", ":"))`. Stored
tags that are not an object count as absent, as `merge_tags` treats them;
an object with a non-string or non-ASCII entry is unusable
(`KeyFacts.TagsUsable` false) and passes.

**After a read-back** (an `Unknown` insert whose row landed, or an
`AlreadyExists` on our own authorization id, §8.4) the canonical bytes are
Python's for that case: Python answers from the authorization it read
back, whose `tags` decode from the sorted payload, so `tags` is emitted in
sorted key order; every other byte is as for `Inserted`. P1's
`unknown_landed` cases are the goldens.

**Stage D reason** R is `_stage_d_eligibility_reason` (`gateway.py:3069-3115`)
with the policy's settings: `stage_d_disabled`, `workspace_not_pilot`
(`stage_d.pilot_workspaces` non-empty and the workspace not in it),
`heartbeats_disabled`, `heartbeat_undeclared` (declaration required and
the boot does not declare), else `not_streaming`. `boot_not_accepted`
cannot occur: the cohort requires an accepted boot.

**The float twin.** `estimated_cost` is `float(m) / 1_000_000` as
pydantic-core writes it in the 200: the shortest round-trip digits, as
`repr`, but plain decimal from `1e-5` (not `1e-4`) up to `1e16`, and an
exponent with no zero padding: `1e-6`, `9e-6`, `0.00001`, `0.000099`,
`0.000482`, `1.0`, `0.0`, `1e+16`, where `repr` gives `1e-06`, `9e-06`,
`1e-05`, `9.9e-05`. For whole microdollars the two differ only for 1 to 99
(checked for every `m` below 2,000 and 20,000 random ones up to 10^15
with pydantic-core 2.46.3). G1's `pyjson` has both: `FormatFloatRepr`
(error bodies and fingerprints) and `FormatFloatPydantic` (the 200), a
follow-up to G1 (G1b, §11); `pyjson_vectors_v1.json` holds both.

## 7. Fingerprint and idempotency

**Idempotency key** (`gateway.py:2635-2644`): `body.idempotency_key` (after
the schema's strip and its 1 to 256 length check, a 400 otherwise) or else
the first `Idempotency-Key` header value as Starlette decodes it (latin-1),
then `str.strip()`; empty is none; over 256 characters is Python's 400.
Go reads the header only when it is sent once with every byte in 0x20 to
0x7E, and strips spaces; anything else passes (`header.idempotency_key`).
None presented: Go mints `str(uuid4())`, hyphenated.

**Material** (`_gateway_authorize_body`, `gateway.py:2667-2702`, as
`prepare_fingerprint` uses it for a non-media request, `1214-1235`):

1. `GatewayAuthorizeRequest.model_dump(exclude_none=True)`
   (`schemas.py:389-453`, `_Lenient`: `extra="allow"`,
   `str_strip_whitespace`): declared fields present and non-null, defaults
   included (`estimated_input_tokens: 1`, `inference_receipt: false`,
   `additional_cost_reservation_microdollars: 0`), `cache_affinity_key`,
   `cache_affinity_explicit`, `idempotency_key_source` and
   `gateway_request_id` excluded. Declared `str` and `list[str]` fields
   are stripped; `input_modalities` (a `Literal` list) is not. The
   top-level keys of the declared `dict[str, Any]` fields (`provider`,
   `trace`, `metadata`, `tags`) are stripped too, a collision keeping the
   first key's position and the last value; their values and anything
   nested are untouched (Go passes on any such key a strip would change:
   `body.dict_key_strip`). Extras keep their keys unstripped and their
   values as decoded, but `exclude_none` drops a top-level extra whose value
   is `null` (a nested `null` stays).
2. Remove `invocation_nonce`; remove `additional_cost_reservation_microdollars`
   when zero and `inference_receipt` when false.
3. `tags`: `validate_tags(body.tags)` when present (an empty object stays
   `{}`), removed when absent.
4. Attribution (`request_attribution.py:53-77`): remove `user`,
   `session_id`, `trace`, `app`, `http_referer`, `app_categories`, then
   add back the validated non-null ones, and `app_categories` only when
   non-empty (`request_attribution.py:48-49`: `[]` is removed); `app` defaults to
   `urlparse(http_referer).hostname` when absent. Go applies that default
   only when the referer matches `^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?([/?#][\x21-\x7e]*)?$`
   (lower-casing the host as `hostname` does); any other referer without
   `app` passes.
5. Remove `api_key_hash`, `api_key_lookup_hash`, `idempotency_key`,
   `spend_lease_admission`; add `workspace_id` and `key_hash`
   (`_gateway_authorize_fingerprint`, `gateway.py:2705-2747`).
6. `json.dumps(material, sort_keys=True, separators=(",", ":"),
   default=str)`, `ensure_ascii` on; the fingerprint is the sha256 hex of
   those bytes.

The cohort has no video, native-batch or partner key, so neither of the
fingerprint's dynamic-key removals applies. Go's canonical encoder (G1)
works over an order-preserving decoded tree with integers of any size
(`big.Int`) and `-0` as `0`; a float anywhere but a `provider.max_price`
limit passes before encoding. A limit Go reads has at most 15 significant
digits, so the double json.loads makes of it reads back as the literal's own
value, and the encoder writes it as repr does (0.950000 as 0.95, 0.00005 as
5e-05); `gwauth`'s tests hold that spelling, worked from the literal's digits
with no float, over two million such literals, and the goldens'
fingerprints hold it to Python's.

## 8. Go packages and structs

### 8.1 `gwstate` (G3, G7)

As merged (G3, G7), and as G10 reads it:

```go
package gwstate

type Pair struct{ Key, Value string } // G10 converts each to gwauth.Tag

// KeyFacts is what the cohort needs of one key's stored body.
type KeyFacts struct {
	Eligible                      bool
	Reason                        string // "" when eligible; else the first of the reasons below
	Hash, LookupHash, WorkspaceID string
	ExpiresAt                     time.Time // zero when the key has none
	Tags                          []Pair    // stored order, eligible keys only
}

// At is the key's eligibility at the request's instant: an expiry at or
// before now is key_expired.
func (k KeyFacts) At(now time.Time) (bool, string)

// WorkspaceFacts is the workspace entity's facts.
type WorkspaceFacts struct {
	Eligible    bool
	Reason      string
	Deleted     bool
	PauseCauses []string // the entity's, sorted, deduplicated
	Federated   bool
}

type Facts struct {
	Key                  KeyFacts
	Workspace            WorkspaceFacts
	BYOKProviders        []string // slugs of the BYOK entity ids "ws#slug"; never a body
	BroadcastDestination bool
}

// Read is what the cache holds for a lookup hash at a request's instant:
// the key entry's status, Found and Facts, and the workspace's credit
// entry's status, CreditRows (complete shards 0 to n-1) and
// store.CreditState{Shards, InDebt, Paused, Latched, Tier, Refused}.
// Usable: key Fresh and found, both facts eligible, credit Fresh with
// complete rows.
func (r Read) Usable() bool
```

The credit rows' pause, debt, latch and tier are `store.CreditState`'s, not
`WorkspaceFacts`', and the gate combines the two (§3). Key reasons, in
Python's order, with the §3 reason each counts as: `key_shape:<field>`
(`key.shape`), no lookup row or key (`key.missing`: Python 401),
`key_disabled` (`key.disabled`, 401), `key_expires_at` (an expiry Go cannot
parse strictly, expired as Python's `is_api_key_expired` treats it) and
`key_expired` (evaluated at the request's instant; `key.expired`, 401),
`key_scope` (non-empty `scopes` without `inference`: 403,
`gateway.py:3274-3288`; `key.scope`), `key_federated` (`federated_home`
set; `key.federated`), `key_tags` and `key_tags_non_ascii` (stored tags Go
cannot read or that `validate_tags` refuses; `tags.merged_invalid`),
`key_app` (`app_id` set; `key.app`), `key_limit` (`limit_microdollars`
set; `key.key_cap`), `key_window_limit` (any of `limit_daily_microdollars`,
`limit_weekly_microdollars`, `limit_monthly_microdollars` set on a key
whose windows Python's authorize enforces, `enforced_window_limits`
non-empty; `key.key_window`), `key_window_alert` (windows set on an
alert-only key, `budget_alert_only` true, for which `enforced_window_limits`
is `{}` and the authorize never checks them; `key.key_window_alert`; Go
reads `budget_alert_only` only on a windowed key, as a JSON bool, and any
other type is `key_shape:budget_alert_only`), `key_budget_strict`
(`key.budget_strict`). The two window reasons are counted apart
(`fast-admission-e2-key-windows.md` §8.1); both pass to Python.
So the §3 key reasons are `key.<reason>` for `missing`, `disabled`,
`expired`, `scope`, `federated`, `app`, `key_cap`, `key_window`,
`key_window_alert`, `budget_strict` and `shape`. They cover `authorize_gateway_typed`'s checks
before its leased branch (the window check, the shard count's
re-validation, the lifetime cap's precheck) and its later arguments
(`app_id`, `budget_alert_only`): each is a key the cohort excludes, so each
is a no-op for a decided request.

### 8.2 `gwauth` request side (G5)

```go
package gwauth

// Headers are the headers authorize reads, every value as received.
type Headers struct {
	ContentType           []string // every Content-Type value (body.content_type)
	IdempotencyKey        []string
	SettlementMode        []string // X-TR-Settlement-Mode
	VideoAllowedProviders bool     // X-Quill-Video-Allowed-Providers present
}

// Request is a GatewayAuthorizeRequest as model_dump(exclude_none=True)
// holds it.
type Request struct {
	Dump                 pyjson.Object // §7 step 1, body order, strings stripped
	Routing              routingsnapshot.Request
	Model                string
	Models               []string // nil when absent
	APIKeyLookupHash     string
	BodyIdempotencyKey   *string
	InvocationNonce      *string
	Tags                 []Tag // body order
	HasTags              bool  // present, even {}
	EstimatedInputTokens int64 // 1 when omitted
	OutputEstimate       int64 // max_tokens, max_completion_tokens, max_output_tokens, else 512
	RequestedRegion      *string
}

// Pass is why a request goes to Python; "" is none.
type Pass struct{ Reason string }

func ParseRequest(body []byte, h Headers) (Request, Pass)

// Identity is the request's idempotency key, scope and fingerprint.
type Identity struct {
	IdempotencyKey string // presented (stripped) or minted
	Presented      bool
	Material       []byte // the bytes hashed
	Fingerprint    string
	Scope          string
}

func IdentityOf(r Request, h Headers, workspaceID, keyHash string, mint func() string) (Identity, Pass)

type Tag struct{ Key, Value string }

// MergeTags is merge_tags(key.tags, body.tags) validated whole (§6);
// any failure, or stored tags Go cannot read (keyTagsUsable false), is
// tags.merged_invalid.
func MergeTags(keyTags []Tag, keyTagsUsable bool, r Request) ([]Tag, Pass)

// NamesInternalModel: model or a models entry in Go's hardcoded set or the
// policy's internal_models (decision 19). ParseRequest applies the
// hardcoded set; G10 calls this with the policy's.
func (r Request) NamesInternalModel(policy []string) bool
```

`pyjson.Object` is G1's insertion-ordered decoded object. `gwauth` imports
`routingsnapshot` and `pyjson`, nothing from `edge`, and not `gwstate`
(which stays dark until G10): G10 converts `gwstate.Pair` to `gwauth.Tag`.
`ParseRequest` answers every §3 request reason; `body.referer` also passes
a bracketed (IPv6) netloc, whose `urlsplit` checks Go does not port, and
`body.evaluator_input` any route type outside the evaluator's chat arm and
any token count beyond int64. `evaluate.estimate_overflow` needs no code of
its own: `Snapshot.Evaluate` passes an estimate beyond int64 ("the estimate
exceeds int64"), and G10 counts that pass under this reason.

### 8.3 `gwauth` compose (G6) and rows (G2)

```go
// ComposeInput is everything Compose needs, as plain values.
type ComposeInput struct {
	At              time.Time // the one clock reading (decision 15)
	AuthorizationID string    // "gwa-" + 32 lowercase hex
	ReservationID   string    // hyphenated uuid4
	Identity        Identity
	WorkspaceID     string
	KeyHash         string
	KeyTags         []Tag // stored order
	Request         Request
	Region          string // choose_region(body.region)
	Regions         []Region
	Candidates      []Candidate // in order; every one Credits
	Estimate        int64       // Result.ModelEstimate
	StageDReason    string
	BootKid         string
	Envelope        string    // Authorized.Envelope
	EndOfLife       time.Time // Authorized.EndOfLife
}

type Region struct {
	ID, Name        string
	Primary         bool
	Enabled         bool
	APIBaseURL      string
	ControlPlaneURL *string
}

type Candidate struct {
	EndpointID, Model, UpstreamModel, Provider, ProviderName string
	InferenceLocation pyjson.Object // the snapshot's; Compose re-orders it
	WaferZDRRequired  bool
}

type Composed struct {
	GenerationID  string
	Authorization AuthorizationRow
	Reservation   ReservationRow
}

// Timing is §6 item 15, in that key order.
type Timing struct {
	TotalMS, SpannerRPCs, KeyLookupMS, RoutingMS, StoreMS, PostCommitMS int64
}

// Stage builds everything but the envelope before the admit; Finish adds it.
func Stage(in ComposeInput) (Staged, error)
func (s Staged) Finish(envelope string, endOfLife time.Time) (Composed, error)

// Render is the 200's bytes, timing last; readBack sorts tags (§6).
func (c Composed) Render(t Timing, readBack bool) []byte

// Unavailable is decision 1's 503 body, timing in the top-level data.
func Unavailable(t Timing) []byte
```

G2 adds the row types to `fastpath/internal/gwauth/rows.go` (types only,
so G6 and G9 build against them in parallel):

```go
type AuthorizationRow struct {
	AuthorizationID        string
	WorkspaceID            string
	KeyHash                string
	ReservationID          string
	ModelID                string
	Provider               string
	UsageType              string // "Credits"
	EstimatedMicrodollars  int64
	CreatedAt              time.Time
	Payload                string
	IdempotencyFingerprint string
	StageDBootKid          string
	InvocationNonce        *string // nil writes NULL
}

// The shards, the reserved amounts and settled take their §5 constants.
type ReservationRow struct {
	ReservationID          string
	WorkspaceID            string
	KeyHash                string
	HoldUsageType          string // "Credits"
	AuthorizationID        string
	IdempotencyScope       string
	IdempotencyFingerprint string
	ExpiresAt              time.Time
	CreatedAt              time.Time
}
```

### 8.4 Admission and store (G4, G9, G11)

```go
package edge

// Admitter is the in-process front door, bound after admission() builds it.
type Admitter interface {
	Authorize(ctx context.Context, a frontdoor.AuthorizeOf) frontdoor.Authorized
	Refund(ctx context.Context, r frontdoor.RefundOf) frontdoor.TerminalAnswer
}
```

The edge is built before the front door (`service.go:334`, `edge.New`;
`admission()` at `546`, `frontdoor.New` at `616`), so `Config.Admitter` is
an atomic holder `admission()` fills; empty, every decide passes with
`owner.unreachable`. `AuthorizeOf` is `{Workspace, Request:
authorization id, Estimate, Stream: false, Boot: []byte(kid)}`
(`frontdoor.go:184-198`), as Python sends it (`gateway.py:5087-5093`). The
refund after `ScopeTaken` or `Failed` (or a `Finish` that refuses after
`Admitted`) is `RefundOf{Envelope, Money:
[]byte(`{"boot":"<kid, base64>","charge":0,"estimate":0}`)}`, Python's
`_fastpath_release_after_failure` (`gateway.py:5104-5133`), sent beside the
pass on a context of its own with 1 s. An `Admitted` with no envelope
passes (`owner.invalid`), with nothing to refund with.

The decide path (G11, `fastpath/internal/edge/decide_path.go`) admits only
a decision `Decided.Admit` hands out: `Decided`'s decision is unexported,
read through `ForShadow` by the shadow alone, and a parser test holds both
rules. Before the admit, the request takes a slot of its lookup hash's
in-flight count (`fastpath/internal/edge/inflight.go`, decision 14), held
to its answer or its pass; past the policy's limit it passes
(`inflight.key`). The
reason it passes with travels with the request to the full shadow
(`decidePassed.reason`), which follows every pass (§11).

```go
package store

type InsertOutcome int

const (
	Inserted   InsertOutcome = iota
	Landed     // AlreadyExists or an outcome not known, and the row read back is ours
	ScopeTaken // AlreadyExists, and our authorization id has no row of ours
	Unknown    // the commit may have applied, and no row of ours was read back
	Failed     // proven not applied
)

// The outcome after the store's one read-back: the caller reads nothing back.
func (s *Store) InsertLeasedAuthorization(ctx context.Context, a gwauth.AuthorizationRow, r gwauth.ReservationRow) InsertOutcome

// Waits for every transaction an insert began, those still waiting for the
// client's session included; the process calls it before closing the client.
func (s *Store) WaitLeasedInserts()
```

The insert is one `client.ReadWriteTransactionWithOptions` (tag
`tr_authorize_leased_edge`) whose callback only buffers the two
`spanner.Insert` mutations and sets a flag; never `Apply`, and never
`ApplyAtLeastOnce`, which may replay a commit that applied. The client
retries `Aborted` itself within the deadline, as Python's
`run_in_transaction_with_retry` retries it within its budget
(`storage_gcp_io.py:338`). The deadline is 1.5 s (decision 12). The outcome, by the error the transaction
returns:

| Error | Outcome | Then |
|---|---|---|
| none | `Inserted` | answer |
| any, with the callback never run before the deadline (no session, no transaction began); checked first | retried once within the deadline; still failing, or the deadline reached first, `Failed` | refund, pass: nothing was sent, and nothing will be: a transaction still waiting for its session at the deadline is abandoned, and its callback refuses when the session comes; so this is never a 503 |
| `AlreadyExists` | read our id back, strong, with a 0.5 s deadline on a fresh context: a row that is ours column for column is `Landed` (every column but the retired spend-lease ones: the ids, workspace, key, model, provider, usage type, estimate, `created_at`, payload, fingerprint, boot kid, invocation nonce and `gateway_request_id` equal to ours, a NULL told from an empty string, and `settled` false with `terminal_at` and the nine typed columns ours leaves NULL still NULL); no row, or one naming another reservation, is `ScopeTaken`; one naming our reservation with other content, or a read error, is `Unknown` | `Landed` answers as after a read-back; `ScopeTaken` refunds and passes (Python replays or 409s). Python re-reads the scope the same way (`storage_gcp.py:5122-5129`) |
| `Aborted`, `InvalidArgument`, `OutOfRange`, `Unimplemented`, with the callback run exactly once | `Failed` | refund, pass: Spanner applied nothing, and these codes are the request's own, so a re-sent commit is answered as the first was |
| `NotFound`, `FailedPrecondition`, `PermissionDenied`, `Unauthenticated`, once the callback has run | `Unknown` | as below: the client re-sends a commit that met `Unavailable` or `ResourceExhausted`, of the same transaction, and returns the re-send's answer. Spanner answers a re-sent commit with the first one's outcome while it remembers the transaction, but nothing guarantees that a re-send refused as a forgotten transaction or for its credentials followed a first commit that did not apply |
| any code but `AlreadyExists`, with the callback run more than once | `Unknown` | as below: the client re-runs the whole transaction after `Aborted`, `ResourceExhausted` with a retry delay, or `Internal` of a broken stream (`retry.go`, `runWithRetryOnAbortedOrFailedInlineBegin`), each of which can be the lost answer to a first commit that applied; the re-run's error proves nothing about it |
| `DeadlineExceeded`, `Canceled`, `Unavailable`, `Internal`, `Unknown`, `ResourceExhausted`, `DataLoss`, the deadline reached with the callback run, any error that is not a gRPC status | `Unknown`, read back | the store reads our id back once, as after `AlreadyExists`, with a fresh 0.5 s deadline of its own: a row of ours is `Landed` and answers as after a read-back; anything else stays `Unknown` and answers decision 1's 503, keeping the hold, as Python does (`storage_gcp.py:5130-5146`, `gateway.py:1794-1807`) |

So `Failed` is only an error before the callback ran, or, with the callback
run exactly once, a code the request alone determines. The insert ends at
its 1.5 s deadline with no grace, and then makes at most its one 0.5 s
read-back. The client (v1.88) waits for its multiplexed session without
the context (up to its session worker's 30 s a creation), so the
transaction runs in a goroutine and the insert returns at the deadline
whatever it is doing: `Failed` if the callback never began by then, and
`Unknown` (read back) if it did. A callback run is counted before the
callback marks its transaction begun, so a deadline that finds it begun
always finds a run (and never answers `Failed`). Three rules follow from
the client:

- The process makes the client's session first (`Store.WarmSession`, the
  first thing `service.Run` does with the client): once the client has
  its multiplexed session it keeps it, and a take returns it at once, so
  no take of the process's (the edge's boot reads and cache fills among
  them) ever waits. The warm-up is one strong read on a context of its own
  that outlasts the two 30 s creations its take can wait behind; a node
  that gets no session does not start.
- The transaction's context never ends while its session take may wait:
  the session worker exits for good when it serves a request whose context
  has ended (`session.go`, `createMultiplexedSession`), and the client
  would then never refresh its session, and would panic at its close
  behind the refresh blocked on it. Only a transaction whose callback has
  begun has its context cancelled at the deadline; one abandoned before
  it keeps a live context, takes its session when it comes, and its
  callback refuses before it buffers anything, so the client neither
  begins nor commits a transaction for it.
- The client must not be closed while such a transaction still waits for
  its session: the client library panics (a send on its closed
  session-request channel). The process drains them first: at shutdown
  the edge waits for its handlers, then its refunds, then
  `WaitLeasedInserts`, and only then does `service.Run` return and the
  caller close the client. With the session warmed the drain is an
  insert's 1.5 s and a refund's 1 s at most, inside the node's 60 s stop
  (`TimeoutStopSec`) after the hand-off (10 s) and the server's
  `Stopping` (10 s). The refunds are best effort at shutdown: the owner
  and the front door may stop first, and a refund they no longer serve
  ends with the lease.

`tr_reservation.created_at` is a commit-timestamp column
(`allow_commit_timestamp`), and Spanner refuses a value in it later than
the commit's own timestamp (`FailedPrecondition`, "Cannot write
timestamps in the future"). Both paths therefore write the commit's
timestamp there (§5), never a clock reading; the authorization row and its
payload keep the reading, a column without `allow_commit_timestamp`. A
clock reading in that column would fail every authorize of a node or
instance whose clock runs ahead of TrueTime by more than the time from its
reading to the commit: Go reads that `FailedPrecondition` as `Unknown` (it
cannot tell it from a re-sent commit's), the 503 with its hold kept, and
each enclave retry carries a new authorization id, so the held
reservations would multiply. The store's tests run the edge an hour ahead
of the emulator, and the service's a second ahead, and both answer.

A refund after an `Unknown` would let an enclave retry replay, through
Python, a row whose hold was given back; so nothing that can follow an
applied commit refunds. Every read is by primary key on
`tr_gateway_authorization`, so no extra index is needed.

**Where Go differs from Python on purpose.** Python's leased insert
classifies a failure by whether a run of its callback finished its
statements, so that its client could have sent a commit (the client sends
one only after a run returns); Go counts a callback run when it begins.
Before a commit could be sent, Python raises the failure whatever the code
but `AlreadyExists` (nothing of ours applied), and the route gives the hold
back; an `AlreadyExists` there goes to `replay()`, as below. Once the
callback has begun, Go answers `Unknown` for every code but `AlreadyExists`
and the four it counts the request's own with the callback run once
(`Aborted`, `InvalidArgument`, `OutOfRange`, `Unimplemented`: `Failed`). So
a `FailedPrecondition` from the statements fails the request with a 500 in
Python, after a refund, and is `Unknown` in Go. An `Aborted` from a
transaction whose callback ran once is `Failed` in Go (refund, pass); in
Python, once a commit could have been sent, it answers 503 after an empty
read-back. `ABORTED` never applies a commit, so Go's refund is safe and
the pass serves the request. In practice the client retries `Aborted`
until the deadline, which then ends the insert as `Unknown`. Python's mark
is conservative in one case: a run that finished its statements and then
sent no commit (the call's RPC budget spent first, so the client refuses
the commit locally) still reads back, and its 503 keeps a hold that
nothing used, which the lease's owner releases at its end of life and
grace.
An `AlreadyExists` whose row is our own authorization is `Landed` in Go.
Python's leased authorize checks for its own row too, more narrowly: it
reads the typed row under its own authorization id (one strong read,
without `get_gateway_authorization`'s fallback to the legacy entity store,
which never holds a leased row), and a row naming the reservation id this
attempt wrote, not settled, is `ACCEPTED` with the hold kept. Python
compares only the id, that reservation id (fresh to the call, so only our
own insert writes it) and `settled`; Go compares every column but the
retired spend-lease ones and answers a row naming our reservation with
other content `Unknown`. Python reads only once a commit could have been
sent: before then the row is not ours, and the `AlreadyExists` goes
straight to `replay()`. Any other row
goes to `replay()`, as before, whose `REPLAY` the route answers by
releasing this attempt's hold; a read that fails is `LeasedOutcomeUnknown`
(the 503, hold kept). Our own row already settled is `rowDoubt`, so
`Unknown`, in Go, while Python replays it and releases the hold; that
release moves no money, since the lease's owner answers a request's later
terminal with its first. (Before the check, Python sent its own unsettled
row to `replay()` as well, and the route released the hold of a request it
was admitting.) The case is a callback run again after a commit that
applied. Go's client runs a callback again after codes that can follow
such a commit (above). Python's runs it again only after `Aborted`, which
Spanner documents as applying nothing, and resends a commit that met a
transport error as the same transaction, so for Python the check is
defensive. G9 holds Go's with a fault-injection test that drops the first
commit's answer; `tests/test_fastpath_leased_own_row.py` holds Python's by
answering an applied commit `Aborted` inside the real Spanner client's
transaction runner.

Once a commit could have been sent, every other failure reads back by the
same check in Python, whatever its code: our row, not settled, is
`ACCEPTED`; no row, another row under our id, our row settled, or a read
that fails is `LeasedOutcomeUnknown` (the 503, hold kept), as Go answers
them once its callback has run more than once (with it run once, Go answers
the four codes above `Failed`). That covers a lost answer or a deadline, `Unknown` (Spanner answers
it when it has lost track of a commit's outcome), `DataLoss`, `Cancelled`,
and a commit the client resent after its stream broke (`Internal`,
`RST_STREAM`) whose resend was refused (`NotFound`, `FailedPrecondition`,
`PermissionDenied`, `Unauthenticated`), the table's rows above. Before,
Python read back only after the six codes of `is_transient_store_error`:
any other code reached the route's catch-all, which released the hold of a
row that may have landed; a transient code before any commit kept the hold
until the lease's owner released it uncharged (its end of life and grace
passed); and a settled row of ours read back after a deadline was
`ACCEPTED`.

**G9 notes.** Classify with `spanner.ErrCode(err)`, which unwraps the
client's error types, not a raw `status.FromError`. Run the admit, the
insert and its read-back detached from the request
(`context.WithoutCancel(r.Context())`) with only the deadlines above, so an
enclave that hangs up mid-commit cannot turn a commit into `Canceled`.

## 9. The decide table (G2)

```sql
-- Who the edge decides for (docs/design/fast-admission-e2-decide.md).
-- No row, or decide false, is Python. tr_fastpath_workspace stays the
-- switch; this table only chooses who decides.
CREATE TABLE tr_fastpath_edge_decide (
  workspace_id STRING(64) NOT NULL,
  cloud STRING(16) NOT NULL,
  region STRING(32) NOT NULL,
  decide BOOL NOT NULL,
  changed_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
) PRIMARY KEY (workspace_id, cloud, region);
```

`store.SetDecide(ctx, workspace, cloud, region, on)`, `ReadDecide(ctx)`
(the whole table, one strong read), `DecideOffAll(ctx)` (every row false,
rows kept). `fastpathctl decide on|off|status WORKSPACE [-cloud gcp]
[-region us-central1]` and `fastpathctl decide-off-all`.
`scripts/deploy/migrate_fastpath.sh` gains this table only; the
production copies of §5 are left alone by the migration: they join the
`production` map in `fastpath/schema/migration_test.go` beside
`tr_reservation` and `tr_entities`, and its `created` pattern learns
`NULL_FILTERED`. An empty table is nobody deciding.

The way back, fastest first: `decide off` for one workspace, then
`decide-off-all`, then `fastpathctl disable` (the front door answers `Off`,
`frontdoor.go:224-226`, which passes), then the node attribute
`fastpath-edge-decide`.

## 10. Vector files

Common to every file: generated by a script under `scripts/fastpath/` with
`--print` (stdout) and default (write), held fresh by a staleness test under
`tests/`; a compact sorted header and one case per line, as
`routing_cases_v1.json` (`scripts/fastpath/routing_cases_vectors.py`,
`render`); cases sorted by a unique `name`; `labels` a sorted list from the
file's vocabulary; instants as integer Unix microseconds in fields ending
`_us`; byte strings that are valid UTF-8 (request bodies, responses,
payloads, entity bodies) as JSON strings holding exactly those bytes; header
pairs as `[[name, value], ...]` with lower-case names, in order. Every id,
clock and envelope is pinned. No workspace, key or digest is real.

### 10.1 `fastpath/testdata/authorize_cases_v1.json` (P1)

`scripts/fastpath/authorize_vectors.py`; `tests/test_fastpath_authorize_vectors.py`
checks staleness. Every case is an HTTP request through the ASGI app
(`trusted_router.main`, the internal surface, a test client), so the
goldens carry what the route function alone does not: FastAPI's body read
and content-type rule, the validation handler's 400, the timing decorator, the
exception handlers. The store is
`tests/fakes/spanner.make_fake_store(request_record_write_mode="typed", ...)`
(as `tests/test_fastpath_pilot_store.py:19-25`) and the front door the
`_Door` fake (`tests/test_fastpath_frontdoor.py`, as
`tests/test_fastpath_pilot_route.py` uses it). The generator pins
`uuid4`, both of Python's clock readings, and `perf_counter` in
`gateway_timing` (so every `_ms` is 0), and records `spanner_rpcs` as the
fake counted it. About 300 cases.

```
{"generator": "scripts/fastpath/authorize_vectors.py",
 "snapshot": "fastpath/testdata/routing_snapshot_v3.body.json",
 "snapshot_sha256": HEX,
 "plane": {"cloud": "gcp", "region": "us-central1"},
 "policy": EDGE_POLICY_BODY,            // §4 body, as an object
 "internal_models": [STR],              // sorted: MONITOR_MODEL_ID and every internal_only model
 "estimated_usage_models": [STR],       // sorted ESTIMATED_USAGE_SNAPSHOT_MODELS
 "internal_token": STR,                 // the TEST internal token every request carries
 "boot_test_key": BOOT_TEST_KEY,        // below
 "boot_auth": BOOT_AUTH,                // below
 "body_expand": STR,                    // the body_expand rule, in words (below)
 "volatile": ["data.timing"],           // compared by shape, not value
 "cases": [CASE, ...]}

BOOT_TEST_KEY = {"kid": STR, "jwk": {...},
                 "seed_hex": HEX,       // the Ed25519 private key's 32-byte seed
                 "seed_preimage": STR,  // seed_hex is sha256 of these UTF-8 bytes
                 "seed": STR}           // that rule, in words
BOOT_AUTH = {"source": STR,             // gateway_boot.py:53-58, boot_auth_digest
             "domain": "tr-authorize-v1", "method": "POST",
             "path": "/internal/gateway/authorize",
             "digest": STR, "signature": STR, "header": STR}   // the rule, in words

CASE = {
 "name": STR, "labels": [STR],
 "at_us": INT,
 "ids": {"authorization_id": STR, "reservation_id": STR, "minted_idempotency_key": STR},
 "admitted": {"envelope": STR, "end_of_life_us": INT,
              "end_of_life": STR},      // the owner's text as it answered (§5's offset rule)
 "insert": "inserted" | "unknown_landed" | "unknown_not_landed"
         | "invalid_argument"                   // refused, the callback run once: Failed, insert.failed passes
         | "failed_precondition"                // refused, run once: Unknown, unavailable
         | "aborted",                           // Aborted once the client's re-runs are spent: Unknown, unavailable
 "request": {"path": STR, "headers": [[STR, STR]], "body": STR,
             "body_expand": {"marker": STR, "repeat": STR, "count": INT}},   // optional
 "boot": {"kid": STR, "verified": BOOL, "image_digest": STR,
          "declares_usage_heartbeat": BOOL, "signature_ok": BOOL},
 "key": {"lookup_body": STR | null, "key_body": STR | null},
 "workspace": {"body": STR | null, "credit_rows": [CREDIT_ROW]},
 "byok_entity_ids": [STR], "broadcast_pointer_ids": [STR],
 "policy_patch": {...},                 // top-level fields replacing the header's
 "facts": {"key": KEY_FACTS, "workspace": WORKSPACE_FACTS},   // §10.3 shapes
 "expect": EXPECT}

CREDIT_ROW = {"shard": INT, "in_debt": BOOL, "trust_tier": INT,
              "trust_latched": BOOL, "billing_pause_causes": [STR]}

TIMING = {"total_ms": INT, "spanner_rpcs": INT, "key_lookup_ms": INT,
          "routing_ms": INT, "store_ms": INT, "post_commit_ms": INT}

EXPECT =
   {"outcome": "answer", "status": 200,
    "response": STR,                    // pre-gzip body
    "generation_id": STR, "estimate_microdollars": INT, "decide_region": STR,
    "fingerprint": HEX, "idempotency_scope": STR,
    "fingerprint_material": STR,        // the exact JSON Python hashed (§7)
    "timing": TIMING,                   // the values inside "response"
    "authorization_row": {               // every column of the table
      "authorization_id": STR, "workspace_id": STR, "key_hash": STR,
      "reservation_id": STR, "model_id": STR, "provider": STR,
      "usage_type": STR, "estimated_microdollars": INT, "settled": false,
      "created_at_us": INT, "terminal_at_us": null, "payload": STR,
      "idempotency_fingerprint": STR, "finalization_outcome": null,
      "finalized_cost_microdollars": null, "started_at_us": null,
      "heartbeat_seq": null, "heartbeat_at_us": null, "heartbeat_hash": null,
      "selected_endpoint_id": null, "delivered_usage": null,
      "pricing_snapshot": null, "stage_d_boot_kid": STR,
      "invocation_nonce": STR | null, "gateway_request_id": STR | null},
    "reservation_row": {                 // RESERVATION_COLUMNS
      "reservation_id": STR, "workspace_id": STR, "key_hash": STR,
      "ws_shard": 0, "credit_shard": 0, "key_shard": 0,
      "credit_reserved_micro": 0, "key_reserved_micro": 0,
      "hold_usage_type": "Credits", "authorization_id": STR,
      "idempotency_scope": STR, "idempotency_fingerprint": STR,
      "expires_at_us": INT,
      "created_at": "commit_timestamp"}, // the commit's timestamp (§5)
    "affinity": {                       // only a body naming a cache_affinity_key (§1 item 5)
      "class": "affinity_cold" | "affinity_warm",   // the rule's class of "response" below
      "sessions": [[STR, NUMBER]],      // (endpoint id, age in seconds) remembered
      "fingerprint": HEX, "idempotency_scope": STR, "fingerprint_material": STR,
      "decide_region": STR,             // the same with or without a session
      "cold_response": STR, "cold_timing": TIMING,  // the answer's own: Python's 200 with no session
      "cold_candidates": [STR], "cold_estimate_microdollars": INT,
      "response": STR, "timing": TIMING,            // Python's 200 with the sessions remembered
      "candidates": [STR], "estimate_microdollars": INT,
      "reservation_microdollars": INT, "cold_reservation_microdollars": INT}}  // the lease's hold in each run (§5)
 | {"outcome": "unavailable", "status": 503,
    "headers": [["retry-after", "1"]], "response": STR, "timing": TIMING,
    "python": {"status": INT, "type": STR | null, "leased": BOOL}}   // only when Python answered otherwise
 | {"outcome": "pass", "reason": STR,   // §3 vocabulary
    "python": {"status": INT, "type": STR | null,
               "leased": BOOL}}         // whether Python took the pilot's lease
```

**Signatures.** Every request whose `boot.signature_ok` is true carries
`x-tr-boot-auth: kid=<kid>,sig=<signature>`, made from the header alone:
the digest is `sha256(domain || method || path || sha256(body))`
(`gateway_boot.py:53-58`, `boot_auth_digest`): `domain` and `method` as
their ASCII bytes, `path` UTF-8, `sha256(body)` the 32 raw bytes of the
digest of the exact body sent, concatenated with no separators; the
signature is deterministic Ed25519 (RFC 8032) over those 32 bytes with
the key whose seed is `seed_hex`, written base64url without padding. The
test key is public by construction and refused outside test mode.

**`body_expand`.** A body too large to keep (the 4 MiB cause of
`body.unparseable`) is stored as a skeleton holding `marker` exactly once,
with `body_expand`; the body sent, signed and hashed is the skeleton with
that one marker replaced by `repeat` written `count` times. A Go test
expands it before use; the Python test sends the expanded bytes.

`"unknown_landed"` expects `answer`, with `tags` in sorted order (§6,
after a read-back); `"unknown_not_landed"`, `"failed_precondition"` and
`"aborted"` expect `unavailable`, and `"invalid_argument"` the
`insert.failed` pass. Go's tests take a case's outcome from its insert's
gRPC code and callback runs through `store.ClassifyInsert`, so a label
cannot drift from §8.4's table. For `"failed_precondition"`, which
Python fails with a 500, the response is Python's own 503 for the same
request with the outcome unknown and not landed, and `python` records the
500. Go's
tests render with the case's `timing` and compare bytes exactly. A pass
case trips exactly one §3 reason and records what Python then answered;
every pass reason has at least one case, `body.content_type`,
`body.unparseable` (each of its causes), `body.internal_model`,
`body.dict_key_strip`, `header.idempotency_key` (repeated, non-ASCII) and
`tags.merged_invalid` (count, bytes, corrupt stored tags) included. Labels: `stage_d.<reason>` (every cohort reason),
`wafer_zdr`, `multi_candidate`, `tags.key_only`, `tags.request_only`,
`tags.merge_overwrite`, `float.exponent`, `float.integral`,
`idempotency.presented_body`, `idempotency.presented_header`,
`idempotency.minted`, `invocation_nonce`, `region.requested`,
`region.default`, `insert.<insert>`, `read_back.sorted_tags`,
`end_of_life.offset` (an owner end of life with a non-UTC offset),
`pass.<reason>`.

The test fake keeps any integer, so a case whose estimate is beyond int64
(`evaluate.estimate_overflow`) records Python's 200 from the fake, where
real Spanner refuses the commit. An answered case also records
`reservation_microdollars`, the credit reservation the front door was asked
to hold (§5, "The two figures"), which the edge's admit must ask for.

**Affinity cases** (`answer:cache_affinity*`, §1 item 5). Each is an
answered case whose body names a `cache_affinity_key`: its answer is
Python's with no session, the cold order, which Go decides and answers
byte for byte with its rows like any answer. The generator runs each twice
in its own world, against a fresh `RoutingState` in the route's place:
with no session (the case's answer), then with the case's `sessions`
remembered under the route's session key (the key's hash, `body.model`,
the region the cold answer chose, the affinity key), each at its age
(`rank` reads the monotonic clock; past 600 s is expired), and records
the second answer under `affinity`. Its class is what that answer is
against the cold one: the same bytes (`affinity_cold`: no session, an
expired one, one for an endpoint not among the candidates, a
`provider.order` naming a provider, under which Python does not re-rank,
or the remembered endpoint already first), or the remembered endpoint
moved to the front of its model's run (the default partition) or of the
list (`provider.sort.partition` none), or, with fallbacks off, kept as the
one candidate at its own estimate (`affinity_warm`). The generator
holds Python's answer with the sessions remembered to
`routing_state.rank`'s rule, written once, without side effects, in
`scripts/fastpath/affinity_rule.py`: the candidates must be exactly the
cold order re-ranked for the last session remembered (`remember`
overwrites) when it is younger than 600 s, among the cold candidates (or,
with fallbacks off, of the primary model) and `provider.order` names no
provider: a stable sort by the model's first-seen rank (unless
`provider.sort.partition` is none), the remembered endpoint first; else
the cold order itself. It refuses any other candidates, and any answer
in which a member outside the first candidate's (`model`,
`upstream_model`, `endpoint_id`, `provider`, `provider_name`,
`inference_location`, `wafer_zdr_required`, `route_candidates`; with
fallbacks off the estimate too) differs from the cold answer's.
`tests/test_fastpath_affinity_rule.py` feeds it the goldens' own answers
and forbidden ones (a promotion under a `provider.order`, a move across
models under the default partition, an expired or overwritten session, a
changed tag or estimate) and sees the refusals. Go's tests decide and
admit each case with its answer's bytes and rows (the pipeline and the
decide path, `checkAffinity`), and hold Python's `response` through the
shadow's comparison: `agree_full` with its rows read back for
`affinity_cold`, a `differ` whose one field is `differ.affinity_warm`,
its rows read against Go's decision in Python's order, for
`affinity_warm` (`TestAffinityIsDecidedInTheColdOrder`,
`TestAffinityWarmIsPythonsRerank`, `TestAWarmRerankIsADifferWithItsRowsRead`).
Labels: the answer's, and `affinity.cold` or `affinity.warm`.

### 10.2 `fastpath/testdata/authorize_fingerprint_v1.json` (P1)

As many bodies as fit under 10 MB (about 14,000 at an enclave body's
size, a 64-hex lookup hash included). Each is sent through the ASGI app as
§10.1's are, on the cohort path: a pilot workspace, the owner admitting,
and every body signed by the TEST boot as §10.1's **Signatures** says. The
fingerprint and scope are read from the reservation row the request
wrote, and a refusal is the status and `error.type` the app answered.

```
{"generator": "scripts/fastpath/authorize_vectors.py",
 "sent_with_every_body": [[STR, STR]], // after the case's headers, in this order:
                                       // x-trustedrouter-internal-token, accept-encoding: identity,
                                       // x-tr-boot-auth (kid=<kid>,sig=<signature over the body>)
 "boot_test_key": BOOT_TEST_KEY, "boot_auth": BOOT_AUTH,   // §10.1's
 "policy": EDGE_POLICY_BODY,
 "cases": [CASE, ...]}

CASE = {
 "name": STR, "labels": [STR],
 "workspace_id": STR, "key_hash": STR,
 "headers": [[STR, STR]], "body": STR,
 "expect":
    {"outcome": "fingerprint", "fingerprint": HEX,
     "idempotency_key": STR | null,    // presented, stripped; null: Go mints
     "idempotency_scope": STR | null}  // null when none presented
  | {"outcome": "refused", "status": INT, "type": STR}}
```

Labels that require Go to pass (decision 4 and §3): `float_present` (a
float that is not a `provider.max_price` limit Go reads),
`lax_coercion`, `duplicate_key`, `strip_ambiguous`, `dict_key_strip`,
`non_ascii_tag`, `referer_not_strict`, `canonical_model_rewrite`,
`native_batch_key`, `partner_key`, `idempotency_key_too_long`,
`idempotency_header_repeated`, `idempotency_header_non_ascii`,
`content_type`, `deep_nesting`, `int_over_4000_digits`, `bom`,
`lone_surrogate` (a lone surrogate escape anywhere: §10.4 has Go refuse
one), `estimate_overflow` (the `estimated_microdollars` Python wrote is
beyond int64: `evaluate.estimate_overflow`).
Descriptive labels: `null_extra` (a top-level extra `null`, dropped),
`null_nested`, `app_categories_empty`, `input_modalities`, `extras`,
`nested_provider`, `nested_trace`, `nested_metadata`, `unicode_extra`,
`int_near_2_63`, `int_beyond_2_63`, `attribution`, `tags`, `tags_empty`,
`whitespace`, `models_list`, `allow_fallbacks_spelling`,
`idempotency_header`, `idempotency_body`, `invocation_nonce`, `defaults`,
`max_price_float` (a float that is a `provider.max_price` limit Go reads:
the value of `prompt` or `completion`, at most nine digits before the point
and six after it, no sign or exponent).

The test's rule: a `fingerprint` case with no pass-required label must be
answered with exactly that fingerprint and scope; one with such a label
must pass; a `refused` case must never be answered (any reason). A
property test generates further bodies and holds Go to never answering
one Python refuses.

### 10.3 `fastpath/testdata/gateway_key_vectors_v1.json` (G3)

`scripts/fastpath/gateway_key_vectors.py` builds real `ApiKey` and
`Workspace` dataclasses, stores them as Python stores them, and applies
Python's own predicates (`is_api_key_expired`, `_assert_gateway_key_scope`,
`key_window_limits`, `enforced_window_limits`, `workspace_billing_paused`);
`tests/test_fastpath_gateway_key_vectors.py` checks staleness.

```
{"generator": "scripts/fastpath/gateway_key_vectors.py", "cases": [CASE, ...]}

CASE = {
 "name": STR, "labels": [STR], "at_us": INT,
 "lookup_hash": STR,
 "lookup_body": STR | null, "key_body": STR | null, "workspace_body": STR | null,
 "credit_rows": [CREDIT_ROW],
 "byok_entity_ids": [STR], "broadcast_pointer_ids": [STR],
 "expect": {
   "key": KEY_FACTS, "workspace": WORKSPACE_FACTS,
   "python": {"status": INT | null, "type": STR | null}}}   // null: Python proceeds

KEY_FACTS = {"lookup_hash": STR, "eligible": BOOL, "reason": STR,
             "hash": STR, "workspace_id": STR, "expires_at_us": INT | null,
             "tags": [[STR, STR]], "tags_usable": BOOL}
WORKSPACE_FACTS = {"workspace_id": STR, "missing": BOOL,
                   "pause_causes": [STR], "in_debt": BOOL,
                   "trust_tier": INT, "federated": BOOL, "deleted": BOOL,
                   "byok_slugs": [STR], "broadcast_pointer": BOOL}
```

`ReadAt` is not in the vectors. Labels name the predicate a case exercises
(`disabled`, `expired.past`, `expired.unparseable`, `scope.inference`,
`scope.other`, `federated`, `app`, `key_cap`, `key_window`, `key_window_alert`,
`budget_strict`, `tags.order`, `tags.not_object`, `tags.non_string`,
`tags.non_ascii`, `workspace.missing`, `pause.entity`, `pause.credit_row`,
`debt`, `tier.latched`, ...).

### 10.4 `fastpath/testdata/pyjson_vectors_v1.json` (G1)

`scripts/fastpath/pyjson_vectors.py` under the repository's Python
(`.python-version`); `tests/test_fastpath_pyjson_vectors.py` checks
staleness.

```
{"generator": "scripts/fastpath/pyjson_vectors.py", "python": "3.12",
 "pydantic_core": "2.46.3",                             // the staleness test fails on an upgrade that changes a float
 "floats":    [{"bits": HEX16, "repr": STR,            // IEEE 754 binary64, big-endian hex; repr(float)
                "pydantic": STR}],                      // TypeAdapter(float).dump_json(x)
 "money":     [{"microdollars": INT, "repr": STR,      // repr(float(m) / 1_000_000)
                "pydantic": STR}],                      // as the 200 writes it
 "strings":   [{"name": STR, "labels": [STR], "source": STR,   // an ASCII JSON string literal
                "ascii": STR, "unicode": STR}],        // json.dumps(s), json.dumps(s, ensure_ascii=False)
 "canonical": [{"name": STR, "labels": [STR], "source": STR,
                "sorted": STR}],                        // json.dumps(json.loads(src), sort_keys=True, separators=(",", ":"), default=str)
 "ordered":   [{"name": STR, "labels": [STR], "source": STR,
                "unicode": STR,                         // json.dumps(json.loads(src), ensure_ascii=False, separators=(",", ":"))
                "pydantic": STR}],                      // TypeAdapter(dict[str, Any]).dump_json(json.loads(src)), objects only
 "isoformat": [{"us": INT, "text": STR}]}               // (EPOCH + timedelta(microseconds=us)).isoformat() with +00:00 as Z
```

Coverage: shortest repr around every exponent switch of both formats (`1e-5`, `1e-4`, `1e16`), subnormals, `-0.0`,
integral floats, `5e-324`, `1.7976931348623157e+308`; escapes (`\"`, `\\`,
`\b`, `\f`, `\n`, `\r`, `\t`, other controls as `\u00XX`, `\u007f` kept
literal by Python, non-BMP as surrogate pairs); integers past 2^63 and
2^64; `-0` as `0`; nested objects and arrays; insertion order kept by
`ordered`. Labels Go must refuse rather than encode: `lone_surrogate`,
`duplicate_key`, `non_finite` (a literal Python decodes to infinity),
`int_over_4000_digits`, `deep_nesting` (past 128 levels).

### 10.5 `fastpath/testdata/edge_policy_v1.{body,manifest}.json` (P2)

§4. `tests/test_edge_policy_publish.py` holds staleness, the signature
refusals (wrong `typ` both ways, test key outside test mode, plane,
audience, binding, freshness), and that the body is its own canonical
encoding.

## 11. Pull requests

"Dark": merged and deployed with no behaviour change. Same wave and group
letter: disjoint files, built in parallel.

| PR | Wave | What | Needs |
|---|---|---|---|
| PR0 | 0 | This document | |
| P1 | 1a | Python authorize goldens: §10.1, §10.2 | PR0 |
| P2 | 1b | Python edge-policy publisher and route, dark: §4, §10.5; a short section in `routing-snapshot-v1.md` | PR0 |
| G1 | 1c | `fastpath/internal/pyjson`: float repr, escaping, canonical and ordered encoders, isoformat; §10.4 | PR0 |
| G1b | 2 | `pyjson.FormatFloatPydantic` and the ordered encoder's pydantic-core mode for the 200; the `pydantic` fields of §10.4 | G1 |
| G2 | 1d | Schema copies, `tr_fastpath_edge_decide`, `store/decide.go`, `fastpathctl decide`, `gwauth/rows.go`; a paragraph in `docs/runbooks/fastpath-turn-off.md` | PR0 |
| G3 | 1e | `store/gatewaykey.go` (`ReadKeyContext`, one strong single-use read mirroring `storage_gcp.py:327-350`, BYOK ids only), `ReadCreditState`, `BootRecord.DeclaresUsageHeartbeat`, `gwstate/facts.go`; §10.3 | PR0 |
| G4 | 1f | `edge/admit.go`, `Config.Admitter`, the holder set in `admission()` | PR0 |
| G5 | 2 | `gwauth` request side: §7, §8.2, the request half of §3; widen the import rule | G1, P1 |
| G6 | 2 | `gwauth` compose: §5, §6, §8.3 | G1, G1b, G2, P1 |
| G7 | 2 | `gwstate/cache.go`: 100k LRU by lookup hash, per-workspace facts, single-flight background fill, strong refresh every 5 s of entries used in the last minute, stale past 15 s, negative 5 s, eviction on Python's 401, 402, 403 or pause 503, `Evict`, `EvictWorkspace` | G3 |
| G8 | 2 | `edge/policy.go` poller, `-edge-policy-url` | P2 |
| G9 | 2 | `store/gatewayauth.go`: §8.4 | G2 |
| P3 | 2 | Python settles Go-shaped rows (test only): settle, refund, disposition, reaper, replay (same key and fingerprint replays, another body 409s), drain | P1 |
| G10 | 3 | `edge/decide.go` pipeline and full-response shadow, `-edge-decide-shadow` (false) | G4 to G9 |
| I1 | 3 | Shadow on: node attributes, `TR_EDGE_POLICY_PUBLISH_ENABLED=true`; then the shadow's sample ("I2 gates" below) | G10 |
| G11 | 4 | Decide path (`edge/decide_path.go`): admit, insert, answer; per-lookup-hash in-flight limit (`edge/inflight.go`); `-edge-decide` (false); the store's one read-back and drain (§8.4); emulator end-to-end test | G10 |
| G12 | 4 | fastpathwatch: decisions, passes by reason, unknown outcomes, `would_admit_python_refused`; runbook; alerts | G11 |
| P4 | 4 | Optional: an `X-TR-Edge-Fastpath` hint (`busy` or `off`, any client copy stripped) so Python skips its own pilot call | G11 |
| I2 | 5 | Decide on for the pilot, node attribute `fastpath-edge-decide=true`, `docs/runbooks/fastpath-edge-decide.md`; the `decide off` first step of decision 17 in place; with G15c pinned, together with I4 after the I3 gate ("With G15c pinned, I3's gate is I2's") | G12, the I2 gates |
| G15a to G15c, P5, P6, I3, I4 | 6 | The edge decides async-v1 requests with Python's admission-off answer: [`fast-admission-e2-g15-async.md`](fast-admission-e2-g15-async.md) §6 | G13 |

**The shadow (G10)** (`fastpath/internal/edge/shadow_full.go`,
`-edge-decide-shadow`, off by default) runs `Decide` for each authorize the
edge passes on, from what the edge holds at its arrival (the cache read at
the request's clock reading, the snapshot, the policy, the decide copy),
off the request path in a bounded set of jobs (512; past it, or past the
64 MiB copy budget, a request is counted `dropped` and passes as it came),
and once Python's answer has passed to the enclave compares the two. It
never admits, inserts or answers, and the proxy never waits for it. It
counts, per snapshot and policy digest:

- `agree_full`: Go would answer, and Python's 200 is, byte for byte, the
  200 Go's decision renders once staged again under Python's
  `authorization_id` and `credit_reservation_id` (so the generation id is
  Go's rule over Python's id) with Python's `timing` values (its keys and
  their order must be §6's): candidates and order, the estimate in
  microdollars and its float bytes, `stage_d`, every member and its order.
  A 200 equal to the read-back rendering (tags sorted, §6) is `agree_full`
  and counted `read_back`.
- `differ` with `differ.<field>`: each top-level member by name,
  `differ.estimate` (microdollars), `differ.estimate_float` (the float's
  bytes, the microdollars equal), `differ.candidates` (the endpoint ids or
  their order), `differ.route_candidates.<member>`, `differ.generation_id`
  (not by rule from Python's id), `differ.timing` (its shape),
  `differ.key_order`, `differ.ids` (Python's ids are not ones Go would
  write), `differ.shape`.
- `differ.affinity_warm` (§1 item 5): a request naming a
  `cache_affinity_key` is compared like any other, and Python's 200 that
  is Go's cold order byte for byte (Python's re-rank changed nothing: no
  session, or one it does not apply, such as an expired one, one for an
  endpoint not among the candidates, one under a `provider.order`, or one
  already first) is `agree_full`. A `differ` carries this one field, and
  no other, when Python's 200 is Go's decision staged again with Python's
  candidates where those are the order `routing_state.rank` gives Go's
  cold order for some endpoint of it remembered: a stable sort by the
  model's first-seen rank (unless `provider.sort.partition` is none) and
  then the remembered endpoint first, never under a `provider.order`
  naming a provider (an empty order names none), at the same estimate;
  or, with fallbacks off, one endpoint of the primary model that Go admits
  with fallbacks on, at the estimate Go names pinned to its provider
  (`Decision.warmOf`, `fastpath/internal/edge/affinity.go`). The bytes
  must match whole, as inserted or as after a read-back (then counted
  `read_back`, as for `agree_full`), so nothing but the first candidate's
  members (and that estimate) differs; any other difference is `differ`
  with its own fields. It is a differ like any other, in `classes`, `cohort` and the
  I2 agree bar, never folded into agreement: the field only says how many
  differs are a warm session Go does not reproduce. Its rows are read
  back (sampled as any comparable request's) and compared with Go's
  decision in Python's order, so a `row.*` field beside it is a row
  difference of its own.
- `would_admit_python_refused.<status>.<type>` (critical, a `CRITICAL` log
  line at once): Go would answer, Python answered a 4xx or its pause 503.
- `python_answered_go_passed.<reason>`: Go would pass with the §3 reason,
  Python answered 200; an idempotent replay is
  `python_answered_go_passed.insert.scope_taken` (Go's insert would have
  found the scope taken).
- `passed.<reason>`: Go would pass and Python refused or failed too
  (Python's 409 `conflict` to a request Go would answer is
  `passed.insert.scope_taken`).
- `passed.inflight.key`: with the decide path on, the shadow follows what
  it passes, and compares the pipeline's decision, which holds no in-flight
  count. A request the decide path passed at its own in-flight limit
  (decision 14) that Python refused at its own (429 `rate_limited`, "Too
  many concurrent requests for this API key" at the policy's limit or "Too
  many concurrent reserves for this API key" when narrowed to 2 under
  reserve pressure, read through) is this class
  (`inFlightAgreed`): both gates declined the key's request at that
  instant and Go answered nothing. Before this class, the 2026-10-31 ramp
  of one key to 20 requests a second paged 83 times: every request the
  shadow decided in that span was an `inflight.key` pass (its `decide`
  count of `on` equal, per node and minute, to the decide path's
  `inflight.key` count), and
  each of the 83 was a Python instance's own gate (8 instances in
  `us-central1` logged `billing.authorize_admission_limited`). Only that
  refusal: any other refusal of an `inflight.key` pass (401, 402, 403, a
  window, the ingress limiter's 429 "Rate limit exceeded", a 429 not read
  through) stays `would_admit_python_refused` and pages, since the pipeline
  decides the key's next request the same with a slot free. Python's
  in-flight 429 to any other request is `inflight_unchecked.<pass>`, below.
  The pipeline's comparison of an
  `inflight.key` pass that Python answered 200 is unchanged (`agree_full`
  or `differ`): it compares the pipeline's decision, which Go would have
  answered with a slot free.
- `inflight_unchecked.<pass>`: Python's in-flight 429 (the same 429, read
  through) to a request the pipeline would admit, which the decide path
  passed at any step but its in-flight gate (after the gate let it in:
  `owner.*`, `budget.spent`, a window, `compose.refused`, `insert.*`; or
  before it, when the
  decide path's own decision passed what the shadow's admits, such as
  `decide.off`, or `workspace.not_enabled` when the node's copy of the
  switch turns the workspace off), or
  `inflight_unchecked.not_decided` when no decide path ran (the shadow
  alone). Go's gate holds a slot only while the decide path decides a
  request (decision 14: from the admit to the answer or the pass); a pass
  after the gate gives it back before Python's authorize takes Python's,
  and a pass before it never took one. A key's requests that Go passes
  are in Python's count and never in Go's, so Go's count says nothing of
  what Python's gate saw: neither an agreement nor a would-admit, and Go
  answered nothing. Counted by the pass, never paged. An earlier text paged this case as "the
  per-process count of decision 14 disagreeing across processes, not
  known to happen". It happened on 2026-11-06 at 03:55Z, after the fast
  path was switched off for a workspace whose requests the pipeline would
  admit: every one passed at `owner.off`, so Go's count of its key stayed
  near zero while a Python instance's reached the limit, and one request
  paged. With the owner off, every such 429 would page. Now that the
  pipeline reads the node's switch copy as a decision gate beside the
  decide row (`docs/design/fast-admission-widening.md` §6.1), such a
  workspace's requests pass at `workspace.not_enabled`, before the
  in-flight gate, and the same 429 is
  `inflight_unchecked.workspace.not_enabled`.
- `funding_unchecked.402.insufficient_credits`: Python's credit refusal
  (402 `insufficient_credits`, read through) of a request the pipeline
  would admit, when the workspace's credit rows, read once by the shadow
  after the refusal, carry no debt mark and neither a row's headroom nor
  their sum reaches the hold the decision takes (`confirmFunding`). Go's
  decision holds no verdict on the balance: what the edge answers is held
  by the front door's reservation under a lease (decision 14), and with
  no lease room the owner is Busy and the request passes to Python, which
  answers this 402. Neither an agreement nor a would-admit: counted,
  never paged. Python answers a workspace marked in debt with the same
  402, and that one Go's `workspace.in_debt` gate should have stopped
  (decision 17), so the mark is what the read is for: a marked row (but
  for `funding_lag`, below), rows that cover the hold, or no read (a
  failure, no token of the limiter in time, no reader) leave the refusal
  `would_admit_python_refused.402.insufficient_credits`, which pages
  with the reason (`funding=marked`, `covered`, `unread`, `limiter`,
  `no_reader`). The limiter is a bucket of five reads refilled at five a
  second, and one queue makes its reads (`fundingQueue`): a refusal is
  put in its workspace's lane, with its hold and the read Python's 402
  names and none of the request's or the answer's bytes, and its
  comparison's job and bytes are given back; it is counted once it is
  settled. The lanes take turns at the tokens. A turn is one strong read
  for every refusal the lane holds, each held to its own hold, or one
  re-read, for a single refusal (`funding_race`, below) or for those that
  share it (`funding_lag`, below), and a lane with several to make takes
  them in turn; so one workspace's burst costs another's read at most one
  token a turn. A token is taken as its read begins, so a
  timer that goes off late finds no more than a full bucket, and every
  refusal a read settles came before it began: a read under way is never
  joined, since it may miss what Python refused on. A refusal whose read
  has not begun within two seconds, or that comes when the node holds
  4,096 unsettled or 512 of its workspace's, or that waits at the node's
  stop, is `limiter`; a read that fails or panics is `unread`. Before the
  queue a refusal that found no token paged at once, as a burst of one
  workspace out of credit did on 2026-12-06 at 22:36Z. The read is strong
  and follows Python's answer, by up to two seconds when it waits, so
  what changes between the two is read as it stands afterwards. Credit freed
  or added reads as `covered`, which the read Python's refusal names
  settles (`funding_race`, below); a mark set since is a lag
  (`funding_lag`, below). A mark cleared since, with the rows still short
  of the hold, is counted as the balance and not paged:
  Python itself clears a stale mark (rows marked whose signed sum is no
  longer negative) inside the refusing request, and its refusal is then
  for the balance, while a mark that stands is still there at the read:
  the wait misses one only if it is cleared within the two seconds.
  Python's first refusal of a workspace with several rows goes by their
  signed sum alone, so it can refuse while one row covers the hold beside
  one that owes; that reads as `covered` and pages. Before the
  read, each such refusal paged: on 2026-11-15 at 05:21Z and 2026-11-16
  at 00:42Z, one request each of a workspace nearly out of credit, with
  no row marked.
- `funding_race.402.insufficient_credits`: the same refusal whose rows,
  read by the shadow after it, are unmarked and cover the hold, while the
  read Python's refusal names did not (`fundingRefusal.covered`). Python's
  internal 402 names it in `X-TR-Credit-Refusal-Read`
  (`trusted_router/credit_refusal_read.py`): the last read of the
  workspace's credit rows after its last authorize transaction, or the
  one it refused on without a transaction. `remembered` is the lock-free
  snapshot that refuses a workspace the process remembers as exhausted,
  `headroom` the snapshot that proves several rows exhausted, and
  `rebalance` the rebalance's locked read: each decides the refusal.
  `heal` is the debt-mark snapshot after a one-row workspace's refused
  transaction: that refusal's conditional UPDATE decided at its own
  instant and read nothing, so this read, after the decision and before
  the answer, corroborates it rather than decided it. The snapshots are
  named with their read timestamp (a multi-use snapshot's, which the
  client keeps; without it Python names no read), the locked read with
  none; the header carries the hold the read was held to and the rows'
  count, signed sum and largest row. The later lease read after a final
  refusal (`_lease_verdict_after_refusal`, `fastpath_lease_headroom_503`)
  is not named. The race is confirmed when Python's read counted the rows
  the shadow's read found, Python held it to the hold the decision takes
  and neither a row nor the sum reached it, and, for a snapshot, the rows
  re-read at exactly its read timestamp (`store.ReadCreditStandingAt`,
  within the funding limiter, a second token that no other refusal
  shares, begun within the same two seconds) are as many, unmarked
  and short too, as the window race is confirmed at Python's read timestamp:
  a hold released or credit added between Python's read and the shadow's.
  Counted, never paged. The locked read is taken on Python's figures
  alone, its row count checked; it reads no debt mark (selecting it would
  lock every row's mark inside the rebalance's transaction), which the
  shadow's own read found unset. Anything else stays the would-admit and
  pages with `race=<why>`: no read named (`none`), `malformed` (another
  form, a read name Python does not write, a locked read with a read
  timestamp), a snapshot without its read timestamp (`read_at_none`),
  other rows than the shadow's (`rows`: Python's `headroom` and
  `rebalance` reads cover shards 0 to n-1 of the count it holds, so a
  cached count behind the rows shows here), another hold (`hold`),
  Python's own read reaching the hold (`python_covers`), no re-read
  (`limiter`, `unread`), or rows re-read at Python's instant that reach
  the hold (`reread_covers`). Rows marked at Python's instant and no more
  at the shadow's read (`reread_marked`) are no race, but a lag when Go's
  facts had no mark (below).
  `edge_funding_race` alerts, apart from the critical page, when the last
  hour's races pass 5% of the credit refusals whose rows the shadow read
  (at least 5): a defect that passed the race test every time would turn
  most refusals into races. On 2026-11-18 at 07:42Z a 32-row workspace
  nearly out of credit, whose concurrent requests' settles swung its sum
  by tens of thousands of microdollars a second, paged `funding=covered`
  (a hold of 82,074, the shadow's sum 87,331): this.
- `funding_lag.402.insufficient_credits`: the same refusal whose rows,
  read by the shadow after it (`funding=marked`) or re-read at Python's
  instant (`funding=covered race=reread_marked`), carry a debt mark they did
  not carry when Go read the facts it decided on (`fundingRefusal.marked`):
  the lag decision 17 allows. The shadow re-reads them
  (`store.ReadCreditStandingAt`, within the funding limiter and the same
  two seconds) at Spanner's own timestamp of the cache's strong read of
  those facts (`store.CreditState.Snapshot`). They are the rows the gate
  had, so a mark in the re-read is one it missed. Facts over 15 s old
  once Go had decided page with no re-read: the gate judges their age at
  the request's arrival (decision 15), and a body may come slowly. So a
  mark that stood for the whole 15 s before a decision always pages. The
  age is by the node's clock and the re-read by Spanner's, and neither
  is held to the other, so a node's clock that is off changes nothing.
  The refusals of a burst that wait together share one re-read, of the
  earliest of their facts, when each was decided within 15 s of them: a
  strong read begun in each one's own 15 s, and one in which a gate that
  works found no mark. A refusal whose mark had gone shares one only with
  others whose mark had gone, decided on the very same facts, and never
  with one whose mark stands. Counted, never paged. Anything else stays the
  would-admit and pages with `lag=<why>`: rows marked then too
  (`reread_marked`), facts that old, read after the decision or at no
  known time (`facts_aged`), or no re-read (`limiter`, `unread`). The
  rate of lags needs no alert: a gate that misses a mark has at most its
  first 15 s called a lag, and the refusals after them page. Before the
  re-read every mark paged, as one 3.8 s old did on 2026-12-07 at
  01:43Z. A mark that was gone when the shadow read paged until it was held
  to Go's facts too, as one that stood for about ten seconds did on
  2026-12-28 at 09:06Z.
- `stale.<cache>`: Go would pass for `cache.<cache>`.
- `python_unavailable` (decision 1's 503: Python's own insert outcome) and
  `python_error.<status>` (any other 5xx): not refusals on the facts.
- `unread.<why>`: Python's answer not read through (not reached, past the
  bound or the budget, not answered within 30 s).

Each request Go would answer also counts its decide row's gate (`on`,
`decide.off`, `cache.decide`): during the soak the decide table is empty,
so every comparison is of a workspace not yet deciding. Rows: for one
comparable request (agree_full or differ, a request naming a
`cache_affinity_key` included; `SampleEvery` 1 by default, the
limiter of at most 5 reads a second bounding Spanner), Python's two rows
are read back by its authorization id
(`ReadAuthorizationForCompare`) and compared with the rows Go's decision
would write staged under Python's ids, its `created_at`, envelope and end
of life, and its idempotency key when the request presented none (checked to be of
the uuid4 form Go mints, `row.idempotency_key_form`; Python's `created_at`
within the request's arrival and its answer, a second's skew either way,
`row.created_at_skew`):
`row.<column>` for each of the authorization's 25 columns (every typed
column, which Python reads before its payload copy, so a NULL Go would
write that Python fills is caught only here), `row.payload.<key>`, and
`row.reservation.<column>` for each of the reservation's 18 (`expires_at`
Python's at least Go's and at most the request's latency and a second
later, §5; `created_at` present, not compared by value, since on either
path it is the commit's timestamp). A row Python's settle or heartbeat reached first is compared on
the columns those leave alone (`moved_on`, or `moved_on_differ` with its
fields); one Python wrote off the pilot's lease (no `fastpath_envelope`) is
`python_not_leased` and not compared. Python's status classifies whether
or not its body was read through (a 4xx unread is
`would_admit_python_refused.<status>.unread`). A Python 401, 402 or 403 (by
status alone), or a pause 503, evicts the lookup hash the request named,
whether the cache held it or not (read leniently from a body the strict
parse passed), and the key's workspace when the cache said which; a 402
that says `key_limit_exceeded` evicts the lookup hash alone. The shadow
does not judge the answer from its own copy: it evicts by the one reading
of the answer as Python sent it that the decide path evicts by (decision
2), whatever its copy held, so the two never evict differently from the
cache they share. Each
`would_admit_python_refused` raises an alert line of kind
`edge_would_admit_python_refused` (the service's `<3>` JSON line, label
`fastpath_alert`; its alert policy is I1's or G12's). An INFO line per
snapshot and policy each minute carries the counts, and one more the
requests dropped, the evictions and the cache's unrefreshed, dropped and
failed reads; no line carries a body, an id, a key or a message.

**The watch and alerts (G12).** Every count line of the decide path and the
shadow counts its period alone, so a span's lines sum to its counts;
`fastpathwatch edge` sums them from Cloud Logging and prints the I2
figures below; the shadow's line counts the requests Go would decide by
class too (`cohort`), and the report prints `differ_affinity_warm`, the
differs that are Python's warm re-rank of Go's cold order (§1 item 5)
(`docs/runbooks/fastpath-watch.md`). The decide path counts
its unavailable answers by the insert's gRPC code (`store` returns it with
the outcome): the code is the transaction's error as `ClassifyInsert`
read it, not a cause, and no code says whether the commit applied (§8.4);
`failed_precondition` can follow a re-sent commit Spanner no longer
remembers, and `deadline_exceeded` the local deadline or the
transaction's own, so several nodes answering unavailable at once point
at what they share, Spanner among it, without proving it. A period with an
unavailable answer raises `edge_decide_unavailable` (an incident that
notifies no one since 2026-11-30: each answer is already Python's), three such periods
with no 200 between them `edge_decide_unavailable_sustained` (a period
that answered nothing neither adds to the run nor ends it), and a pass past decision 12's 1 s at
the edge or 25 s in all `edge_decide_pass_slow` (one slow only by its body's read, beside
another `at_edge.body` on the same node within ten periods, and one slow only by its boot
phase, beside another `at_edge.boot` on the same node within ten periods; decision 12); each kind has its policy
(`infra/fastpath_alerts.tf`) and runbook row
(`docs/runbooks/fastpath-alerts.md`).

**I2 gates:** a sample, not a calendar. The shadow has compared at least
3,000 comparable requests (`agree_full` plus `differ`: Go would answer
and Python answered a 200 that is not a replay, requests naming a
`cache_affinity_key` included, their warm re-ranks among the differs as
`differ.affinity_warm`), spanning at least 24 hours of wall
clock and at least three distinct policy digests and two distinct
snapshot digests, all read with `fastpathwatch edge -since` the start of
the current release's soak: the counts from before a node re-pin or a
route weight change are kept apart and do not count. The bar is 3,000 because I2
begins with one workspace and widens one group at a time, each widening
read against the same ratio and zero-count gates on its own traffic: the
sample proves Go's answer matches Python's on the cohort, and at 3,000
a defect on 0.2% of requests is seen at least once with probability
99.75% (1 - 0.998^3000), while a defect on 0.1% is seen with 95%. Each count line
carries the period (a minute) before its timestamp, and `-since` selects
lines by timestamp, so the sample starts at the first count line on every
node that is a full period after the last change, the last node's restart
onto the release or the weight's apply, found from the lines' timestamps
per node (`docs/runbooks/fastpath-watch.md`): `-since` is the latest of
those, the period that crosses a change is before it, and during a rolling
re-pin so is every line of a node still on the old release. The sample
starts over from there. The calendar bound measured time, not evidence;
the sample bound measures what the gate reads. `fastpathwatch edge` does
not print the digests: it sums the shadow's lines over them, so the
distinct digests of the span are counted from the lines' `snapshot=` and
`policy=` among the lines with comparable requests, with the `gcloud
logging read` of `fastpath-watch.md`, for now. Then `agree_full` at least 99.5% of
the comparable requests with every difference
explained (a `differ.affinity_warm`, Python's warm re-rank, is explained
by its name and still counts against the 99.5%, `differ_affinity_warm`
saying how many of the differs it is); every other cohort-eligible request (Go would answer, each
counted by its decide row's gate) accounted for by class
(`cohort_by_class`: Python's errors, unavailable answers and unread
answers, the scope taken, replays, Python's per-key in-flight 429
read through, `passed.inflight.key` or `inflight_unchecked.*`, and its
credit refusal of a workspace whose rows cannot take the hold,
`funding_unchecked.*`, or could not when Python read them,
`funding_race.*`, or were marked in debt only since Go read its facts,
`funding_lag.*`); zero
`differ.estimate*` and zero
`row.idempotency_fingerprint`, with no field counted `other` (a period's
fields past the line's bound, which could hide either); zero
`would_admit_python_refused` beyond key-revocation lag; the stale-pass rate
(`stale` over `followed`: every request the shadow compared) recorded. `fastpathwatch
edge` prints each figure. Requests carrying `X-TR-Settlement-Mode` pass with
`header.settlement_async` and are not comparable until G15c is pinned;
the I2 decision records the settlement-header pass share,
`settlement_header_pass_share` (those passes in `classes` over
`followed`, requests naming a `cache_affinity_key` among them), read from
the shadow's count lines until G15c's watch prints it. It is a pass share
under one reason
(any header value counts, and a request tripping an earlier reason is
counted there), not the async-v1 share of traffic and not the share I2
does not cover
([`fast-admission-e2-g15-async.md`](fast-admission-e2-g15-async.md) §5, §6.2).
`decide on` for an operator-owned workspace first, then the pilot
workspace.

**With G15c pinned, I3's gate is I2's** (decided 2026-10-27). The
comparable requests above are sync requests, and on the 892bd7593 soak
none of the shadow's followed requests was one: they passed with
`header.settlement_async`, `boot.signature` (the AWS and Azure planes,
E5), `body.stream` or `evaluate.pass`. The I2 sample could not reach
3,000 on that traffic at any edge weight. So the I3 gate of
[`fast-admission-e2-g15-async.md`](fast-admission-e2-g15-async.md) §6.2,
read over the same span and digest rules, gates I2 and I4 together, and
the 3,000-comparable minimum above no longer applies. Every other I2 bar
still holds, over all the span's comparable requests: on G15c the shadow
counts sync and async-v1 comparisons alike in `agree_full` and `differ`,
so these are not sync-only figures. `agree_full` at least 99.5%, every
difference explained (so a sync difference fails the gate on its own and
cannot hide in the ratio), zero `differ.estimate*`, zero
`row.idempotency_fingerprint`, no field counted `other`, zero
`would_admit_python_refused` beyond key-revocation lag, `cohort_by_class`
accounted for and the stale-pass rate recorded.
Once the gate is green the switches go in §6.2's step 4 order: the async
setting first (it changes nothing while no decide row is on), then
`decide on` for an operator-owned workspace, then the pilot workspace.
