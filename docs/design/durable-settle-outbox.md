# Durable settle outbox

Status: **design v2 hardened + Increment 1 (storage) landed; Increments 2–4
remain.** The fast kill-switch half of #43/#33 shipped (#109/#110). A multi-agent
adversarial review of design v1 found 4 critical correctness defects (v1 would
have silently lost charges while reporting them "recovered"); v2 folds in the 7
must-fix items. Joseph approved building it in codex-gated increments; the
prod-enable flag flip stays owner-gated. **See §11 for the implementation status
& handoff — read that first if you are picking this up.**

## 1. Problem

When the attested gateway (quill-cloud-proxy enclave) finishes a request it calls
`POST /internal/gateway/settle` with token actuals; `_settle_gateway_authorization`
books the real cost against the reservation (`typed_finalize_gateway_authorization`
for typed reservations, the legacy path otherwise). The reservation is one-shot:
a second settle on an already-settled authorization returns `already_settled`.

The gap is a **settle that never lands**: the enclave computed actuals but the
settle failed and retries exhausted (Spanner blip during finalize, a crash after
computing cost but before commit, a partition outliving the enclave's retry
budget). The hold then sits until `reap_expired_reservations` reclaims it — and
the reaper **releases the hold WITHOUT booking a charge** (`actual_micro=0`,
`success=False`): a completed request served **for free**. Bounded and rare today,
but a whale multiplies the rare loss into real dollars and a correlated Spanner
incident loses a burst at once. `reap_expired_reservations`'s own docstring names
the outbox as the planned fix.

## 2. Goal

Recover completed-but-settle-lost charges — no request that ran is released free —
without ever double-charging, without a new hot-path deadlock, and with **zero
behavior change until deliberately enabled** (default-off).

## 3. The correctness spine (READ FIRST — v1 got this wrong)

The single most important fact, established by the review against the source:

> **When the reaper free-releases, it flips `tr_reservation.settled=true` but does
> NOT mark the `gateway_authorization` entity settled** (only
> `typed_finalize_atomic` does that, `storage_gcp_authorize.py:422-425`). So a
> post-reaper drain that re-derives "settled?" from `authorization.settled`
> (`gateway.py:714`) sees **False**, proceeds, loses the `claim_reservation`
> race (`won=False`), books **nothing**, returns `finalized=False`, and — in v1 —
> marks the outbox row "done" and increments a "recovered" metric. **The charge
> is permanently lost and the dashboard calls it healthy.**

Consequences that shape the whole v2 design:

- **The reaper guard is the SOLE correctness mechanism.** "Drain cadence < reaper
  `expires_at`" buys *latency/liveness only* — it is NOT a safety guarantee. Once
  the reaper wins, the charge is gone. Correctness must not depend on the drain
  winning a race.
- **`finalized=False` is ambiguous** — it means (a) already charged inline, (b)
  reaper released it free (charge lost), or (c) no credit reservation. The drain
  MUST NOT collapse these to "done". It needs a **richer finalize outcome**
  (see the §6 `ApplyOutcome` contract) and must treat
  `already_released_free` on a row that intended a charge as an **invariant
  violation → alert, never silently done**.
- The **double-charge direction is already safe**: `claim_reservation` is
  first-writer-wins, so N inline+drain replays book at most once. v2 must preserve
  that and only fix the lost-charge direction.

## 4. Reaper guard — the real interlock (fixes MF1/MF2/MF3)

The reaper must not free-release a hold the outbox still intends to charge.

1. **In-transaction re-check, not a snapshot filter (MF2).** `reap_expired_reservations`
   scans candidates on a read-only snapshot and then settles each in a *separate*
   `settle_atomic` txn. Adding `NOT EXISTS(tr_settle_outbox …)` to the snapshot
   SELECT evaluates the guard at snapshot time — an enqueue committing between the
   scan and the per-row claim would be missed and the hold free-released. So the
   guard is re-checked **inside `settle_atomic`'s read-write claim transaction**
   (a strong read of `tr_settle_outbox` by `authorization_id`) when invoked from
   the reaper path; if an intent row exists, **abort the free-release**. The
   snapshot-scan check is an advisory optimization; the in-txn re-check is the
   interlock, serialized by Spanner against a concurrent enqueue. (The reaper
   SELECT must also project `authorization_id` — it currently projects only
   `reservation_id`.)
2. **Dead rows FREEZE the hold, they don't release it (MF3).** The guard suppresses
   the reaper for `status IN ('pending','dead')`. A `dead` row (drain gave up)
   means "we have actuals for a request that ran but can't apply them" — the hold
   must be **frozen for a human**, never auto-freed at `actual=0`. A distinct,
   human-set terminal state `release_approved` is the ONLY status the reaper may
   free on. Dead-row runbook: engineer inspects, usually applies a manual
   charge/adjustment (replay no-ops once settled), then sets `release_approved`.
3. **The fake must model the guard or the tests are theater (MF6).** The fake
   Spanner matches the reaper by the substring `FROM tr_reservation WHERE
   settled=false AND expires_at` (`tests/fakes/spanner.py:523`). Adding a
   `NOT EXISTS` subquery leaves that substring intact, so the fake still matches
   the generic branch and **silently ignores the guard** — every guard test would
   pass even with the guard removed. Required: a dedicated fake matcher that
   detects `tr_settle_outbox` + the status predicate and filters candidates
   against a fake outbox table *before* the generic reaper branch, and tests that
   assert **both** directions (a reservation WITH a pending/dead row is skipped;
   a guard-column/status typo makes a test FAIL). General rule (add to the fake's
   header): *any predicate added to an already-matched SQL string needs a
   corresponding fake change or the fake masks it.*

## 5. Table + enqueue — native INSERT-as-claim, frozen inputs (fixes MF4/MF5/MF7)

### 5.1 `tr_settle_outbox` is a NATIVE Spanner table, not the broadcast upsert (MF7)

v1 said "mirror the broadcast durable-job pattern." That is right for the **state
machine** (pending/done/dead + lease + exponential backoff + max_attempts) but
WRONG for persistence: the broadcast store writes jobs via `write_entity` — a
last-write-wins UPSERT with a per-call `bdel_{uuid}` id — which has **no PK
uniqueness and cannot raise `ALREADY_EXISTS`**. The exactly-once argument depends
on **INSERT-as-claim**, which is the *typed-counter* mechanism
(`storage_gcp_counter_dml` INSERT-DML raising `AlreadyExists`), not broadcast.
So: `tr_settle_outbox` is a native Spanner table with a real PRIMARY KEY, enqueued
via INSERT DML that raises `AlreadyExists`. Mirror broadcast's *state machine*,
not its storage. **InMemory backend: no-op/unsupported** (durability needs
Spanner); the mechanism is only active on `spanner-clickhouse`.

### 5.2 Primary key handles settle-vs-refund polarity (SF1)

One authorization can be targeted by a **settle** (`success=True`, `/settle`) and
a **refund** (`success=False`, `/refund`); `success` is not in the request body,
it's decided by the route. Key the row on **`(authorization_id, intent_kind)`**
where `intent_kind ∈ {settle, refund}`, so the two intents never clobber each
other. On `ALREADY_EXISTS` for a still-`pending` row of the same kind, **UPDATE
the stored body/frozen inputs to the latest delivery** (the enclave may retry with
corrected token counts, SF9) rather than freezing the first delivery.

### 5.3 Columns — store FROZEN, fully-resolved settle inputs (MF4/MF5)

Do **not** store only the raw token counts and re-run routing+pricing at drain
time — a drain that runs after a pricing/endpoint change (common: the recovery
drain often runs across the very deploy following an incident) would book a
different amount, and a retired endpoint would 400/500 → churn to dead. Persist
what the inline attempt already resolved:

| column               | type         | note                                              |
|----------------------|--------------|---------------------------------------------------|
| `authorization_id`   | STRING       | PK part 1                                          |
| `intent_kind`        | STRING       | PK part 2: `settle` / `refund`                     |
| `settle_origin`      | STRING       | **`typed` / `legacy`, captured from the SAME `is_typed_reservation` decision the inline attempt used** (MF4) |
| `reservation_id`     | STRING       | the credit reservation id                          |
| `actual_cost_micro`  | INT64        | **frozen** cost computed by the inline attempt     |
| `selected_endpoint_id` | STRING     | frozen (for the generation record)                 |
| `model_id`           | STRING       | frozen                                             |
| `selected_usage_type`| STRING       | frozen                                             |
| `settle_body`        | STRING(MAX)  | allowlisted metadata needed to repair activity; never prompt/output/tool arguments |
| `status`             | STRING       | `pending` / `done` / `dead` / `release_approved`   |
| `attempts`           | INT64        |                                                    |
| `next_attempt_at`    | TIMESTAMP    |                                                    |
| `lease_owner` / `leased_until` | STRING / TIMESTAMP | drain lease                          |
| `created_at` / `updated_at` | TIMESTAMP |                                                   |
| `terminal_at`        | TIMESTAMP    | NULL until repair is complete; starts 30-day TTL   |
| `queue_shard`        | INT64        | generated stable hash of the PK, range 0–15         |

DDL: guarded `CREATE TABLE` plus a generated stored `queue_shard`, and a
`NULL_FILTERED` due index on `(queue_shard, next_attempt_at)`. Terminal rows set
`next_attempt_at=NULL`, so completed history is absent from the index. The shard
must lead the monotonic timestamp: an index on `(status, next_attempt_at)` sends
every pending insert and immediate done transition to the same moving key range
and becomes a Spanner write hotspot. A full-table scan under a whale burst is
also unacceptable, so the drain forces the sparse sharded index. All DDL uses
the same `table_exists`/`column_exists`/`index_exists` guards the typed-counter
migration actually uses (SF10).

### 5.4 Enqueue ordering

Enqueue (INSERT) **before** the inline settle, gated on `settle_outbox_enabled`
(default **False**). Durable the instant the INSERT commits; a crash anywhere
after is recoverable. On inline success, `UPDATE status='done'`. When the flag is
off, the settle path is byte-identical to today (the enqueue is the only added
statement and it's skipped). Honest scope (MF/SF5): this recovers losses **after
the enqueue INSERT commits** — a crash between receiving the POST and the enqueue
still relies on the enclave re-delivering; quantify recovery as "finalize-after-
enqueue failures", not "all losses".

Flag-on hot-path cost: two additional sequential Spanner commits on settle
(enqueue before finalize, done-mark after finalize), accepted for the gated
cohort.

## 6. Drain — apply the FROZEN amount via a narrow primitive (fixes MF4/MF5/SF7)

`POST /internal/gateway/settle-outbox/drain?limit=N` (internal-token auth),
lease-claims due `pending` rows and for each:

- Routes on the **stored `settle_origin`**, immune to serving-env changes after
  enqueue (MF4). If `settle_origin='typed'` but the typed
  store is currently unavailable, **PARK** the row (retry later) — never reroute to
  legacy, never dead-letter.
- Applies the **frozen `actual_cost_micro`** through a **narrow finalize primitive**
  (counter claim + `gateway_authorization` finalize + activity index), NOT the
  full `_settle_gateway_authorization` HTTP handler — which would re-run pricing
  and re-fire non-idempotent side effects (budget alerts, auto-refill, metadata
  broadcast, provider-benchmark samples) on every replay (SF7).
- The frozen amount has no exceptions. Rows whose `settle_body` carries a
  retired settlement kind (`regional_lease` or `spend_lease`, from the pilots
  removed in 2026-09) are dead-lettered as `invalid_row` when still unsettled,
  and the settle route answers 409 for those kinds; the frozen-cost rewrite that
  once clamped spend-lease charges is gone with the pilot.
- Interprets the **richer finalize outcome** (§3): `settled_now` or
  `already_settled_with_charge` → `status='done'`; `already_released_free` on a
  row that intended a charge → **`dead` + alert** (the reaper beat us — invariant
  violation, do not report "recovered"); deterministic non-retryable errors →
  `dead` (no page); transient → backoff. After `max_attempts` → `dead` + alert.
- Drained generations never reach metadata-broadcast
  destinations.
- Drained refunds record no provider-error benchmark sample.
- A Bigtable activity failure parks the row without consuming retry attempts.
  The generation ID and benchmark ID are deterministic, so replay is
  idempotent. Only a confirmed activity write allows the outbox to become
  `done`, clear `settle_body`, and set the reservation, authorization, and
  outbox terminal retention timestamps in the same transaction. The
  authorization keeps only its content-free replay record so a client
  idempotency key remains valid for the full window.
- Final `ApplyOutcome` contract for the drain:
  `settled_now` → done. `already_settled_with_charge` means done for settle
  intent; for refund intent with a charged reservation, done plus the same
  low-priority review flag as legacy (a kept charge beat a refund intent, and
  typed has strictly better information so it must not alert less). A frozen
  `actual_cost_micro=0` replay is in this benign bucket even when the typed
  reservation booked 0. `already_released_free` means a real settle charge was
  lost unless the row intent is refund. `already_settled_legacy` → done, plus a
  low-priority review flag if a sibling refund-intent row exists for that
  authorization. `reservation_missing` → dead + alert: the row references an
  authorization/reservation that does not exist, so replay cannot repair the
  deterministic broken reference. `park_typed_unavailable` covers missing typed
  capability and transient typed-store outages at all three store touchpoints:
  pre-read, finalize, and disambiguation read; release the lease and do not
  increment attempts. An intent whose lease has not decided it is parked too, at
  any age, and spends no attempt, unless it has no creation time. `invalid_row`
  is deterministic dead; any other `error` uses transient backoff.
- `mark` updates status/lease/next_attempt_at/attempts in a **single lease-fenced
  conditional-DML transaction** on the native row (SF8) — do NOT copy broadcast's
  non-atomic delete-then-write index rewrite.

## 7. Exactly-once argument (corrected)

- **INSERT-as-claim** keyed by `(authorization_id, intent_kind)` → at most one
  intent per (auth, kind).
- **Apply** (inline or drain) goes through the first-writer-wins
  `claim_reservation` gate → N replays book at most once (double-charge safe).
- **Lost-charge safety rests ENTIRELY on the reaper guard** (§4): the reaper never
  frees a hold with a `pending`/`dead` outbox row, re-checked in-transaction. It is
  NOT provided by "drain wins the race" (v1's false claim).
- Residual, explicitly accepted in v1: a crash between the inline finalize commit
  and the `status='done'` UPDATE leaves a `pending` row for an already-charged auth
  — safe (drain replay → `already_settled_with_charge` → done), just a redundant
  replay (SF4). **Closed 2026-09-02:** the outbox does share the instance, and the
  typed finalize now writes `status='done'` in the same transaction as the charge
  (`typed_finalize_atomic(settle_outbox_done=...)` →
  `mark_done_unleased_tx`). The lease fence is unchanged: a row a drain worker
  owns at that moment is left `pending` and the drain re-derives `done`. The
  legacy finalize contract still marks in a separate commit. Measured motivation:
  `mark_ms` was a full multi-region commit on every settle (p50 224–709 ms, p90
  ~775 ms), one of three serial commits behind the ~3 s settle p90.
- **One-commit settle (2026-10):** on the happy path the enqueue folds in too.
  `typed_finalize_atomic(settle_outbox_intent=...)` INSERTs the intent already
  resolved (exactly the row `mark(done=True)` leaves: status `done`, one
  attempt, `terminal_at` armed, body dropped, no due time) together with the
  enqueue's retention clears and the done-mark's retention resolution, in the
  commit that claims the reservation and books the holds; the post-response
  benchmark INSERT rides in the same batch. Per authorize+settle round trip:
  4 read-write commits → 2. Any deviation (claim already taken, reservation or
  typed authorization missing, intent already recorded, release row-count,
  abort after retries, the attempt's 5 s budget, an unknown commit outcome)
  rolls back and runs the unchanged two-commit flow above. That is safe even
  when the one commit landed but reported failure: the fallback enqueue finds
  the `done` row (ALREADY_EXISTS, refresh fenced on `pending`), its finalize
  claims 0 rows, and any intent created afterwards (a concurrent sibling
  refund) drains to `already_settled_with_charge`, never a second charge.
  Before the one commit lands nothing is durable and the enclave's redelivery
  covers it, exactly as before the enqueue committed; the reaper still
  serializes against it on the `settled=false` claim.
- **A contended one commit defers to the drain (2026-11):** when the attempt
  fails with a transient store error (`is_transient_store_error`: aborted,
  deadline, unavailable, overload) and the fallback enqueue then inserts the
  intent, the settle answers `intent_durable` without the inline finalize and
  the drain charges it. The insert proves the one commit did not land; the
  inline finalize would have spent the rest of the route's budget on the same
  hot counter rows. On 2026-11-02 one workspace's 8-minute burst ran every
  settle through both (p50 ~18 s), and that second pass was most of the
  contention on its credit and key rows. A decline, or an enqueue that finds
  an existing row (the unknown-outcome case above), keeps the two-commit flow.
  Behind `TR_SETTLE_CONTENTION_DEFERS_TO_DRAIN` (`false` is the way back). The
  intent is due at once (no inline finalize to race); a refill attached to it
  gets its own due time, keeping the 60 s grace so it follows the charge. These settles take the drain's accepted losses (§6 addendum: no
  metadata broadcast, budget-alert email or provider-error benchmark), and for
  a contended burst that is every generation in it, not a rare crash. The
  inline route's other post-settle work is skipped too: routing-state and
  cache-affinity observation, and the user-provided model's dispatch outcome.
  Each logs `settle timing ... commit_path=deferred`. Until the drain charges
  it the hold stays booked. The dedicated drain worker
  (`trusted-router-settle-drain`, 1 s poll, concurrency 4, claim batch 4)
  applies one intent per workspace at a time in each process, so a bursting
  workspace's deferred charges queue there rather than contend; its holds stay
  booked for the queue's length.

## 8. Rollout (default-off, Joseph-gated)

1. Guarded additive DDL (table + generated shard + sparse sharded due index) —
   safe pre-code. Keep any legacy due index until every region has passed its
   canary on code that forces the new index, then retire it after production
   smoke succeeds.
2. Merge the mechanism with `settle_outbox_enabled=False` **and the reaper guard
   active-but-inert** (an empty `tr_settle_outbox` makes `NOT EXISTS` always true,
   so the reaper is byte-identical to today). Dead code otherwise.
3. Shadow: enable enqueue only (write rows, still rely on inline settle + guard),
   watch `dead`-row count + a **truthful** "recovered vs lost-to-reaper" metric
   split (§3).
4. Flip `settle_outbox_enabled=True` fully once shadow is clean. **Billing
   prod-behavior flip → Joseph's explicit go** (typed-cutover bar).
5. Retention is handled by the drain's done-row purge (default 30 days);
   `pending`/`dead`/`release_approved` are never auto-deleted.

## 9. Open question for the owner (unchanged — §6 of v1)

The in-repo outbox recovers **control-plane-side** losses (settle reached the
control plane at least once, then finalize failed/crashed). It does **not** cover
"enclave computed actuals but never delivered" (total partition beyond the
enclave's retry budget) — that needs a quill-cloud-proxy change (cross-repo,
`NO PRs` / push-to-main with Joseph's go). Recommendation: ship the control-plane
outbox first, then decide enclave-side durability from the observed lost/`dead`
rate.

### 9.1 Enclave-side outbox: the router's contract (E4 R1 + R2 + R3)

The enclave half is being built as E1–E3 in quill-cloud-proxy (#588 declares
`capabilities.usage_heartbeat` at boot registration; #590 freezes settle and
refund terminals as exact bytes, `FrozenTerminal` / `PostFrozenTerminal`;
#595 parks undeliverable frozen terminals as GCS objects, §9.2). The router
provides, dark by default:

- **Boot registration declarations** (`POST /internal/gateway/spend-lease/register-boot`,
  `capabilities` object, JSON booleans, unknown names ignored): alongside
  `usage_heartbeat` and `stream_open_heartbeat`, R2 stores
  `idempotency_key_source` and `settle_outbox` as
  `GatewayBoot.declares_idempotency_key_source` / `declares_settle_outbox`.
  A registration that omits one withdraws it; a body from before R2 reads
  as undeclared. The record is the `gateway_boot` entity body (no DDL).
- **`idempotency_key_source` on authorize** (R1, #2002): excluded from the
  idempotency fingerprint, never a 422. R2 classifies a `gateway` mark as
  `gateway` only when the key has the minted shape, the boot signature
  verified **and** that boot declared `idempotency_key_source`; otherwise
  `legacy`, with `gateway.idempotency_key_source_mismatch
  reason=key_shape|boot_unverified|capability_undeclared`. Nothing consumes
  the classification yet.
- **Authorize boot context**: `idempotency_key_source_declared` and
  `settle_outbox_declared` sit next to `heartbeat_declared`. Nothing gates
  on `settle_outbox_declared` yet; it is where a later increment reads it.
- **Terminals**: the outbox replays frozen bytes to the existing
  `/internal/gateway/settle` and `/refund` routes, whose answers
  (`settled`, `already_settled`, `intent_durable`, `reaped_snapshot`) are
  unchanged. R2 adds no route, flag or column. R3 verifies `X-TR-Boot-Auth`
  on both routes when it is present (§9.2); no enclave sends it on a
  terminal today, so production behaviour is unchanged. The objects and the
  replay rules are §9.2.

### 9.2 Enclave outbox objects (quill-cloud-proxy #595)

The contract both repos implement. The enclave writes; a later sweeper (a
sibling enclave holding a time lease; its own PR, out of scope here) replays.

- **Object.** GCS, create-only (`ifGenerationMatch=0`), under the
  attested pool identity, named
  `trustedrouter-settle-outbox/v1/pending/<kind>/<authorization_id>/<sha256(body)[:16]>.json`
  with `kind` ∈ {`settle`, `refund`} derived from the terminal's path
  (`/internal/gateway/settle`, `/internal/gateway/refund`); an empty or
  unsafe `authorization_id` goes under `unnamed/`. The envelope is JSON,
  `version: 1`, fields `kind`, `path`, `body` (base64 of the exact bytes the
  enclave would have sent), `body_sha256`, `base_url` (the pinned authority,
  empty when unpinned), `boot_auth`, `boot_kid`, `authorization_id` (read
  from the body), `reason` (enclave-side metadata: `retry_exhausted`,
  `evicted`, `queue_full`, `queue_disabled`, `shutdown`; the router never
  reads it), `attempts`, `written_at`. A repeat create of the same bytes
  answers 412 and is durable. A differing body for the same authorization
  (a corrected redelivery, SF9) is a second object; both replay. A reader
  refuses another version, a non-terminal path, or a body whose digest does
  not match.
- **Replay.** The sweeper POSTs the exact bytes to `base_url + path`, with
  no `X-TR-Settlement-Mode` or `X-TR-Settlement-Shadow` header (a frozen
  terminal never carried them). Idempotency is the existing
  `authorization_id` disposition, and that holds today: a settled or
  refunded authorization answers `already_settled: true` with its stored
  outcome before the body is priced, so a second body with different token
  counts books nothing and raises no conflict; the first writer's charge
  stands (§7). An authorization the control plane still holds open is
  settled from the replayed bytes as an ordinary first delivery. The
  answers the sweeper must treat as terminal, not retry: 2xx with
  `already_settled` or `settled`; 404 (an authorization the control plane
  never saw, or one past its retention); 409 for a retired settlement kind
  (`regional_lease`, `spend_lease`), the one 409 the settle path raises.
  A 401 `unauthorized` with `reason: boot_not_accepted` is a refused
  `X-TR-Boot-Auth` (below): the object is unverifiable, so the sweeper
  quarantines it rather than retrying it. 5xx and transport errors retry
  under the sweeper's lease. No replay marker exists; if the router ever
  wants one, the sweeper adds it at send time and the stored body stays the
  exact bytes.
- **Boot auth on terminals.** `X-TR-Boot-Auth: kid=<kid>,sig=<b64url>` over
  `spendlease.AuthorizeDigest("POST", path, body)` =
  `sha256("tr-authorize-v1" || "POST" || path || sha256(body))`, signed by
  the **authorizing** boot (`kid` == `authorization.stage_d_boot_kid`, which
  authorize sets for every verified boot); the connection's sender need not
  be that boot, so a sibling replays without the writer's key. R3 reads
  the header on `/settle` and `/refund` through the heartbeat verifier
  (`_gateway_boot_auth_accepted`), once the authorization is loaded and
  before any disposition read or money write. Present and verified against
  the authorizing boot: the terminal proceeds. Absent: the unsigned
  behaviour, unchanged. Authorization with no boot kid: the header is
  **ignored, not rejected** (settles were never signed before #595) and
  logged with its kid. Present but failing verification, naming another
  kid, malformed or repeated: 401 `unauthorized`, `reason:
  boot_not_accepted`, the status the heartbeat gate and the disposition
  lookup use for the same failure. A refusal books nothing and reads no
  disposition, so the retry with a correct header settles exactly once and
  an already-settled outcome is not disclosed to an unverified sender. The
  outcome (`verified`, `absent`, `ignored_no_boot_kid`) rides on the
  `settle timing` log line; a refusal logs
  `gateway.terminal_boot_auth_refused` with both kids and nothing else.
  No knob: the header is verified whenever it is present. An object without
  `boot_auth` (a boot that started no registration path, so its
  `RegisteredBootSigner` is nil) is unverified: the sweeper must not replay
  it as trusted, since the bucket grant is pool-wide create-only, gated on
  Confidential Space, debug off, STABLE, the project and the workload SA,
  not on an image digest. The sweeper **quarantines** an unverifiable
  object (no `boot_auth`, a 401 on replay, a digest that does not match);
  it never deletes one, and it logs the object's kid.
- **Capability.** A boot declares `capabilities.settle_outbox: true`
  exactly when its outbox is configured and writable
  (`QUILL_SETTLE_OUTBOX_BUCKET` set, GCP only), which #595 does. The router
  records it (§9.1, R2) and a later increment may gate replay acceptance on
  it.

## 10. Test plan (full pyramid, guard-aware)

- **Unit (fake Spanner, guard actually modeled — MF6):** INSERT-as-claim idempotency
  (double-INSERT → one row, `ALREADY_EXISTS` updates a pending row's frozen inputs);
  drain applies frozen cost via the narrow primitive; the richer finalize outcome
  distinguishes already-charged / released-free / missing; backoff → dead; the fake
  filters reaper candidates by the outbox guard and a guard typo makes a test FAIL.
- **Reaper interlock:** a reservation with a `pending` OR `dead` row is NOT
  free-released; one with `release_approved` IS; the in-txn re-check beats an
  enqueue that commits between the reaper snapshot and its claim txn (MF2).
- **Origin fidelity (MF4):** a typed row drains typed even with the mirror flag
  flipped off after enqueue; parks (not dead) when the typed store is unavailable.
- **Cost determinism (MF5):** a drain after a simulated pricing/endpoint change
  books the frozen amount, not the recomputed one; a retired endpoint does not 400.
- **Integration:** authorize → inline settle fails → reaper suppressed by the
  pending row → drain recovers the frozen charge → balance reflects real cost, not
  a free release; and the lost-to-reaper path alerts rather than silently "done".
- **Index regression:** generated shards are non-null and bounded; done rows
  clear `next_attempt_at`; due reads force the sparse sharded index; deployment
  refuses to retire the legacy index before the generated column and replacement
  index are fully readable.

## 10.1 2026-07-30 production hotspot correction

The first production schema used `(status, next_attempt_at)`. Synthetic monitor
bursts exposed repeated settlement aborts, 10–16 second successful settle
requests, and lock waits concentrated on the pending timestamp edge. At the
time, 569,350 completed rows also remained in the non-null-filtered index.

The correction is rolling-safe:

1. Spanner generates `queue_shard` from immutable primary-key columns, so old
   revisions need no write-path change.
2. `tr_settle_outbox_due_v2` is null-filtered and begins with `queue_shard`.
3. New code forces v2 for due scans.
4. Regional canaries and production smoke run while both indexes exist.
5. A guarded post-rollout script verifies v2 and drops the legacy index.

Do not respond to this alert pattern by weakening billing latency thresholds or
reducing synthetic coverage. The monitor exposed a real hot-path scaling defect.

## Appendix — review provenance

v2 folds a 7-item must-fix set (4 critical) plus 10 should-fix items from a
6-critic + synthesizer adversarial review of v1 (each finding confirmed against
source). Headline defect caught: v1's "even if the reaper wins, the drain recovers
the charge" was **false** — it would silently lose charges and rate the shadow gate
healthy. The underlying mechanism (durable intent + idempotent claim-gated apply +
reaper guard) is sound; the corrections make the guard the sole in-transaction
correctness authority, freeze cost+origin in the row, use a native INSERT-as-claim
table, and make the fake actually model the guard.

## 11. Implementation status & handoff (2026-07-03)

Read this first if you are continuing the outbox build.

### What is DONE and merged
- **Design v2** (§1–§10) — hardened by a 6-critic adversarial review; the 4
  critical + 3 other must-fix items are folded in. Trust §3–§4 as the correctness
  spine: the reaper `NOT-EXISTS(pending|dead)` guard is the SOLE lost-charge
  authority; drain cadence is latency only.
- **Increment 1 — native-table storage (dormant)** = PR #113 (branch
  `settle-outbox-storage`), codex **PASS** after 3 rounds, full suite 1216 green.
  Adds:
  - Historical v1 `tr_settle_outbox` DDL (PK `(authorization_id, intent_kind)` +
    `(status, next_attempt_at)` index), superseded by the sharded sparse index in
    §10.1.
  - `settle_outbox_enabled: bool = False` in `config.py`.
  - `SettleOutboxRow` in `storage_models.py` (frozen inputs: `actual_cost_micro`,
    `settle_origin`, `reservation_id`, `selected_endpoint_id`, `model_id`,
    `selected_usage_type`).
  - `SpannerSettleOutbox` in `storage_gcp_settle_outbox.py`: `enqueue`
    (INSERT-as-claim, refresh-latest ONLY on an unclaimed pending row → returns
    `ENQ_INSERTED|ENQ_REFRESHED|ENQ_LEASED|ENQ_EXISTS_TERMINAL`), `due`/`claim`
    (lease-fenced), `mark` (backoff→`dead` at max_attempts), `has_intent`
    (the reaper-guard predicate: freezes on `pending`/`dead`, NOT
    `done`/`release_approved`), `get`.
  - Wired as `self.settle_outbox` on `SpannerStore` only. **No live
    caller yet** — dormant.
  - Fake Spanner models the table AND asserts every load-bearing SQL predicate
    (`_require_pred`) so a dropped predicate FAILS a test (the MF6 guarantee).
  - Tests: `tests/test_settle_outbox_storage.py` (11).

- **Increment 2 — reaper in-txn guard (MF1/MF2/MF3)** = PR #116. `settle_atomic`
  and `reap_expired_reservations` now freeze pending/dead outbox rows and fake
  SQL asserts the guard predicates.
- **Increment 3 — frozen-cost apply primitive (MF5/SF3/SF7)** = PR #118.
  `apply_frozen_settle` applies stored origin/cost via the narrow 8-outcome
  contract without the full HTTP settle side effects.
- **Increment 4 — enqueue-at-settle + drain endpoint** = this PR. Live settle
  enqueues frozen rows before inline finalize, marks done only on inline success,
  and `/internal/gateway/settle-outbox/drain` claims and resolves rows.

### What REMAINS — operator rollout

The remaining operator steps are the §8 rollout sequence: apply the guarded DDL,
then Joseph decides when to flip `settle_outbox_enabled=True`.

### HARD constraints (do not violate)
- **codex-review BEFORE merge on every billing PR. Do NOT arm auto-merge-on-green
  in parallel with codex** — CI can merge before codex's verdict returns (this
  happened once this session, PR #109; the merged code was dormant so no harm, but
  gate the merge trigger on codex PASS).
- **Default-off. The prod-enable flip (`settle_outbox_enabled=True`) is Joseph's
  call** — same bar as the typed-enforcement cutover. Increments 2–4 must be inert
  when off / when the table is empty.
- `gh pr merge --squash` only; keep main green.
- **CI runs `uv run ruff check .` and mypy REPO-WIDE** — run those (not just
  file-targeted) before pushing (an unsorted import in `storage_gcp.py` red-failed
  #113's CI even though targeted ruff passed).
- Never raw-DML prod billing tables; DDL goes through the guarded migrate script.
- Scope: **control-plane-only** (§9). The enclave-durability half is cross-repo
  (`quill-cloud-proxy`, NO PRs) and needs Joseph's separate go — do not start it.

### Gotchas learned this session
- **Fake fidelity (MF6):** the fake is a substring SQL interpreter; adding a
  predicate to an already-matched query is invisible unless the fake asserts it.
  Always `_require_pred` load-bearing predicates (incl. the PK) so a typo fails.
- **Live-lease races:** a claimed row stays `status='pending'`; any UPDATE that
  should not touch an in-flight row must also fence on `(leased_until IS NULL OR
  leased_until < @now)`.
- **Test pollution:** never mutate `sys.modules` in a test (poisons later tests);
  do fresh-import checks in a subprocess.
- Branch hygiene: verify a clean working tree before `git rebase` (stash-juggling
  left conflict cruft this session; `git reset --hard HEAD` recovered it).

### Session ledger (all merged unless noted)
#106 gateway_authorize extract · #107+#108 catalog split (1592→620) · #109
kill-switch + #110 honesty · #111 design v1 + #112 design v2 · **#113 outbox
Increment 1 (landing)** · #114 closed (dup of main's makora fix `2c03e20`).
