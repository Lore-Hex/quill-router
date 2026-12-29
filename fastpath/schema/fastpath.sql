-- The fast admission service's schema: its own tables, which
-- scripts/deploy/migrate_fastpath.sh creates in production, statement for
-- statement (docs/design/fast-admission-production-rollout.md, W4; a test
-- holds the two equal), and copies of the production tables and indexes it
-- shares (tr_credit_balance, tr_key_limit, tr_reservation and its indexes
-- by expiry, open by expiry, by idempotency scope and by authorization,
-- tr_entities, tr_gateway_authorization, tr_generation and its index by end,
-- tr_settle_outbox and the two analytics outboxes), which the migration
-- leaves alone. The emulator's databases in CI are made from it whole.
--
-- GoogleSQL, statements separated by semicolons. Section numbers are the
-- design's (docs/design/fast-admission-and-batched-settlement.md). The
-- design fixes what is stored; where a column's form is the service's own
-- choice, its comment says so.

-- Credit rows, as production's scripts/deploy/migrate_typed_counters.sh
-- creates them, word for word, so the service's statements meet production's
-- columns, nullability and defaults; a test holds the two equal. Grants,
-- raises, bookings and returns move `reserved` and `total_usage`, covering
-- moves `total_credits`, and `in_debt` is the debt mark (§4.7), NULL on rows
-- older than the column, so read COALESCE(in_debt, FALSE).
CREATE TABLE tr_credit_balance (
  workspace_id STRING(64) NOT NULL,
  shard INT64 NOT NULL DEFAULT (0),
  total_credits INT64 NOT NULL DEFAULT (0),
  total_usage INT64 NOT NULL DEFAULT (0),
  reserved INT64 NOT NULL DEFAULT (0),
  trust_tier INT64 DEFAULT (0),
  trust_computed_at TIMESTAMP,
  trust_latched_at TIMESTAMP,
  trust_override_tier INT64,
  billing_pause_causes ARRAY<STRING(32)>,
  pause_epoch INT64 DEFAULT (0),
  trust_reconciled_through TIMESTAMP,
  in_debt BOOL DEFAULT (FALSE),
  source_updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true),
  updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true),
) PRIMARY KEY (workspace_id, shard);

-- Key counters, as production's scripts/deploy/migrate_typed_counters.sh
-- creates them, word for word; a test holds the two equal. The edge reads
-- a windowed key's rows for its window check, outside any transaction
-- (docs/design/fast-admission-e2-key-windows.md section 4.3): each window's
-- usage and start, and the limits mirrored from the key's entity. The auditor
-- books a marked settle's usage on them (-write-settles) and inserts and deletes
-- none. Databases older than the window columns have them nullable (the script
-- adds them so), so the service reads every one as nullable.
CREATE TABLE tr_key_limit (
    key_hash STRING(64) NOT NULL,
    shard INT64 NOT NULL DEFAULT (0),
    limit_micro INT64,
    usage INT64 NOT NULL DEFAULT (0),
    byok_usage INT64 NOT NULL DEFAULT (0),
    reserved INT64 NOT NULL DEFAULT (0),
    include_byok BOOL NOT NULL DEFAULT (true),
    day_limit_micro INT64,
    week_limit_micro INT64,
    month_limit_micro INT64,
    day_usage INT64 NOT NULL DEFAULT (0),
    day_start TIMESTAMP,
    week_usage INT64 NOT NULL DEFAULT (0),
    week_start TIMESTAMP,
    month_usage INT64 NOT NULL DEFAULT (0),
    month_start TIMESTAMP,
    source_updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true),
    updated_at TIMESTAMP OPTIONS (allow_commit_timestamp=true),
  ) PRIMARY KEY (key_hash, shard);

-- Reservations, as production's scripts/deploy/migrate_typed_counters.sh
-- creates them, word for word, with the index by expiry: today's
-- synchronous holds, which a credit shard's `reserved` carries beside its
-- leases' (§4.7's combined identity), and which the audit reads unsettled,
-- through the index. The edge's decide path inserts a leased request's, and the
-- auditor settles a marked one's (-write-settles); a test holds the two equal,
-- and the migration leaves both alone.
CREATE TABLE tr_reservation (
    reservation_id STRING(64) NOT NULL,
    workspace_id STRING(64),
    key_hash STRING(64),
    ws_shard INT64,
    credit_shard INT64 NOT NULL DEFAULT (0),
    key_shard INT64,
    credit_reserved_micro INT64,
    key_reserved_micro INT64,
    actual_micro INT64,
    hold_usage_type STRING(16),
    settled_usage_type STRING(16),
    authorization_id STRING(64),
    settled BOOL NOT NULL DEFAULT (false),
    idempotency_scope STRING(256),
    idempotency_fingerprint STRING(64),
    created_at TIMESTAMP OPTIONS (allow_commit_timestamp=true),
    expires_at TIMESTAMP,
    terminal_at TIMESTAMP,
    open_shard INT64 AS (IF(settled, NULL, MOD(MOD(FARM_FINGERPRINT(reservation_id), 16) + 16, 16))),
    open_expires_at TIMESTAMP AS (IF(settled, NULL, COALESCE(expires_at, TIMESTAMP '9999-12-31T23:59:59.999999999Z'))),
  ) PRIMARY KEY (reservation_id);

CREATE INDEX tr_reservation_by_expiry ON tr_reservation (settled, expires_at);

-- Production's unique index on a reservation's idempotency scope, as
-- scripts/deploy/migrate_typed_counters.sh makes it, word for word: two
-- authorizations of one scope cannot both land, whichever path writes them,
-- so it is what arbitrates a retried authorization. A test holds the two
-- equal, and the migration leaves it alone.
CREATE UNIQUE NULL_FILTERED INDEX tr_reservation_by_idemp
    ON tr_reservation (idempotency_scope);

-- Production's index of reservations by authorization, as
-- scripts/deploy/migrate_typed_counters.sh makes it, word for word: an
-- authorization's reservation found from the authorization alone, as the
-- edge reads an authorization's rows back. A test holds the two equal, and
-- the migration leaves it alone.
CREATE NULL_FILTERED INDEX tr_reservation_by_authorization
    ON tr_reservation (authorization_id);

-- Production's sharded index of open reservations by expiry
-- (docs/design/fast-admission-time-ordered-indexes.md, index 2), as
-- scripts/deploy/migrate_typed_counters.sh makes it, word for word; a test
-- holds the two equal, and the migration leaves it alone.
CREATE NULL_FILTERED INDEX tr_reservation_open_by_expiry
    ON tr_reservation (open_shard, open_expires_at);

-- Production's authorizations, as scripts/deploy/migrate_request_retention.sh
-- makes the table, word for word, with every column
-- scripts/deploy/migrate_spend_lease.sh has added to it since, in its order,
-- so the emulator's rows meet production's columns, types and nullability.
-- Production's 30-day row deletion policy on terminal_at is left out, as it
-- is from tr_reservation here. The edge's decide path inserts it, and the auditor
-- settles a marked one (-write-settles); a test holds the two equal, and the
-- migration leaves it alone.
CREATE TABLE tr_gateway_authorization (
    authorization_id STRING(64) NOT NULL,
    workspace_id STRING(64) NOT NULL,
    key_hash STRING(64) NOT NULL,
    reservation_id STRING(64),
    model_id STRING(256) NOT NULL,
    provider STRING(64) NOT NULL,
    usage_type STRING(16) NOT NULL,
    estimated_microdollars INT64 NOT NULL,
    settled BOOL NOT NULL DEFAULT (false),
    created_at TIMESTAMP NOT NULL,
    terminal_at TIMESTAMP,
    payload STRING(MAX),
    spend_lease_id STRING(64),
    spend_lease_gen INT64,
    spend_lease_allocated_micro INT64,
    spend_lease_token STRING(MAX),
    spend_lease_status STRING(16),
    spend_lease_exp TIMESTAMP,
    idempotency_fingerprint STRING(64),
    finalization_outcome STRING(32),
    finalized_cost_microdollars INT64,
    spend_lease_admission_receipt STRING(MAX),
    spend_lease_receipt_hash STRING(64),
    started_at TIMESTAMP,
    heartbeat_seq INT64,
    heartbeat_at TIMESTAMP,
    heartbeat_hash STRING(64),
    selected_endpoint_id STRING(128),
    delivered_usage STRING(MAX),
    pricing_snapshot STRING(MAX),
    stage_d_boot_kid STRING(128),
    invocation_nonce STRING(64),
    gateway_request_id STRING(37),
    lease_id STRING(32),
    zero_reap_at TIMESTAMP OPTIONS (allow_commit_timestamp=true),
    finalized_generation_id STRING(128),
    lease_mark STRING(16),
    settle_origins ARRAY<STRING(32)>
  ) PRIMARY KEY (authorization_id);

-- Production's index of the leased rows by their lease and whether they have
-- settled (docs/design/fast-admission-terminals.md, section 4.1), as
-- scripts/deploy/migrate_spend_lease.sh makes it, word for word; a test
-- holds the two equal, and the migration leaves it alone. "No open row names
-- this lease" is a seek on (lease, settled = false) that returns nothing,
-- and the auditor retires a lease only then. An entry moves when its row
-- settles, in whatever transaction sets settled, so no writer clears
-- anything; a row with no lease has no entry. created_at is stored for "an
-- open row of this lease was admitted before T", which reads the lease's
-- open entries and nothing else.
CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_lease
    ON tr_gateway_authorization (lease_id, settled) STORING (created_at);

-- Production's index of the refunds that were a zero reap's (section 4.4):
-- the settle that follows one finds its row by key, and the gate that says
-- none is left asks for one entry here.
CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_zero_reap
    ON tr_gateway_authorization (zero_reap_at);

-- Production's index of the marked rows, those whose settle's records are the
-- auditor's to write (section 4.1), by mark and whether they have settled:
-- the open ones are counted by a seek on (a mark's value, settled = false).
CREATE NULL_FILTERED INDEX tr_gateway_authorization_by_mark
    ON tr_gateway_authorization (lease_mark, settled);

-- Production's generations, as scripts/deploy/migrate_generation_records.sh
-- makes the table, word for word, so the emulator's rows meet production's
-- columns, types and nullability. Production's 30-day row deletion policy on
-- terminal_at is left out, as it is from tr_reservation and
-- tr_gateway_authorization here. The auditor inserts a marked settle's
-- (-write-settles), and the service reads it by primary key.
-- tests/test_migrate_generation_records.py holds the two equal, and the migration
-- leaves it alone.
CREATE TABLE tr_generation (
  generation_id STRING(128) NOT NULL,
  workspace_id STRING(64) NOT NULL,
  key_hash STRING(128) NOT NULL,
  created_at TIMESTAMP NOT NULL,
  terminal_at TIMESTAMP NOT NULL,
  payload STRING(MAX) NOT NULL,
  end_shard INT64 AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16)),
) PRIMARY KEY (generation_id);

-- Production's sharded delivery-check index on tr_generation
-- (docs/design/fast-admission-time-ordered-indexes.md, index 1), as
-- scripts/deploy/migrate_generation_records.sh makes it, word for word; the same
-- test holds the two equal, and the migration leaves it alone.
CREATE INDEX tr_generation_by_end ON tr_generation(end_shard, terminal_at DESC);

-- Production's settle intents, as scripts/deploy/migrate_typed_counters.sh
-- makes the table, word for word; the columns other scripts have added since
-- are left out, as nothing here names one. The settle writer (section 4.4)
-- reads, by the prefix authorization_id, whether an authorization has an intent
-- that is not finished, and writes none. A test holds the two equal, and the
-- migration leaves it alone.
CREATE TABLE tr_settle_outbox (
    authorization_id STRING(64) NOT NULL,
    intent_kind STRING(16) NOT NULL,
    settle_origin STRING(16) NOT NULL,
    reservation_id STRING(64),
    actual_cost_micro INT64 NOT NULL,
    selected_endpoint_id STRING(128),
    model_id STRING(128),
    selected_usage_type STRING(16),
    settle_body STRING(MAX),
    status STRING(24) NOT NULL DEFAULT ('pending'),
    attempts INT64 NOT NULL DEFAULT (0),
    last_error STRING(MAX),
    next_attempt_at TIMESTAMP,
    lease_owner STRING(64),
    leased_until TIMESTAMP,
    created_at TIMESTAMP,
    updated_at TIMESTAMP,
    terminal_at TIMESTAMP,
    auto_refill_workspace_id STRING(64),
    auto_refill_status STRING(24),
    auto_refill_attempts INT64 NOT NULL DEFAULT (0),
    auto_refill_last_error STRING(MAX),
    auto_refill_next_attempt_at TIMESTAMP,
    auto_refill_lease_owner STRING(64),
    auto_refill_leased_until TIMESTAMP,
    auto_refill_enqueued_at TIMESTAMP,
    auto_refill_updated_at TIMESTAMP,
    auto_refill_terminal_at TIMESTAMP,
    queue_shard INT64 NOT NULL AS (
      MOD(
        MOD(FARM_FINGERPRINT(CONCAT(authorization_id, '#', intent_kind)), 16) + 16,
        16
      )
    ) STORED,
  ) PRIMARY KEY (authorization_id, intent_kind);

-- Production's two analytics outboxes, as
-- scripts/deploy/migrate_operational_analytics_outbox.sh and
-- scripts/deploy/migrate_analytics_outbox.sh make them, word for word, but for
-- their row deletion policies. The settle writer inserts a won settle's
-- activity event in the first and its benchmark in the second, and reads
-- neither. A test holds each equal, and the migration leaves them alone.
CREATE TABLE tr_operational_analytics_outbox (
    shard INT64 NOT NULL,
    commit_ts TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    event_kind STRING(32) NOT NULL,
    event_id STRING(128) NOT NULL,
    payload STRING(MAX) NOT NULL,
  ) PRIMARY KEY (shard, commit_ts, event_kind, event_id);

CREATE TABLE tr_analytics_outbox (
    shard INT64 NOT NULL,
    commit_ts TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    event_id STRING(128) NOT NULL,
    payload STRING(MAX) NOT NULL,
  ) PRIMARY KEY (shard, commit_ts, event_id);

-- Production's entity table, as scripts/deploy/infra.sh creates
-- it, word for word: the edge reads an enclave's registered boot from it
-- by primary key (kind `spend_lease_boot`, id the key id). The service
-- never writes it; the migration leaves it alone.
CREATE TABLE tr_entities (
    kind STRING(64) NOT NULL,
    id STRING(512) NOT NULL,
    body STRING(MAX) NOT NULL,
    updated_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
  ) PRIMARY KEY (kind, id);

-- Leases (§4.2), keyed by workspace first, since a grant reads the
-- workspace's leases under its lock.
CREATE TABLE tr_lease (
  workspace_id STRING(64) NOT NULL,
  -- Minted by the caller, so a retried grant finds its lease: 16 random
  -- bytes, base64url. It names the lease in every authorization (§4.9).
  lease_id STRING(32) NOT NULL,
  region STRING(32) NOT NULL,
  -- The workspace shard the lease serves (§4.3), not a credit shard.
  workspace_shard INT64 NOT NULL,
  owner_node STRING(128) NOT NULL,
  owner_epoch INT64 NOT NULL,
  state STRING(16) NOT NULL,
  -- The money (§4.2, §4.7): L as granted, the allocation reserved across the
  -- donors, and what is booked against it. The allocation grows by the
  -- owner's shortfall writes (shortfall_total) and the drain log's raises,
  -- a front door's append's or an auditor's reap's (door_raised), and
  -- shrinks by returns (returned); consumption beyond it
  -- is booked as usage (fault_usage). The last three columns are the
  -- spike's, so that the accounting is a check on the row.
  granted INT64 NOT NULL,
  allocation INT64 NOT NULL,
  consumed INT64 NOT NULL DEFAULT (0),
  shortfall_total INT64 NOT NULL DEFAULT (0),
  door_raised INT64 NOT NULL DEFAULT (0),
  returned INT64 NOT NULL DEFAULT (0),
  fault_usage INT64 NOT NULL DEFAULT (0),
  -- Spanner's time: renewals extend it, and it never moves back.
  expiry TIMESTAMP NOT NULL,
  revoked BOOL NOT NULL DEFAULT (FALSE),
  revoked_at TIMESTAMP,
  key_status_version INT64 NOT NULL,
  -- The auditor's progress (§4.8): the version every commit is conditional
  -- on, the highest owner sequence number applied, the last tick, the sum
  -- the checkpoints are audited against, the sequence number of the applied
  -- final checkpoint or manifest that listed the open holds (NULL until a
  -- whole list is applied), the alert (the first audit fault's sequence
  -- number), and the gap that stops the lease.
  commit_version INT64 NOT NULL DEFAULT (0),
  applied_seq INT64 NOT NULL DEFAULT (0),
  last_tick INT64 NOT NULL DEFAULT (0),
  audit_osum INT64 NOT NULL DEFAULT (0),
  holds_listed_seq INT64,
  audit_fault_seq INT64,
  gap_seq INT64,
  -- Draining (§4.8): the fence F, the boundary S and its publish time T,
  -- and who marked it.
  fence_time TIMESTAMP,
  boundary_seq INT64,
  boundary_publish_time TIMESTAMP,
  drained_by STRING(16),
  -- Closing (§4.5, §4.8): when, by whom, and from when the row may go: set
  -- once the lease is closed and no pack has pending work, and kept seven
  -- days after, as the answers to refused appends need.
  closed_at TIMESTAMP,
  close_kind STRING(16),
  retire_at TIMESTAMP,
  CONSTRAINT tr_lease_state CHECK (state IN ('open', 'draining', 'closed')),
  CONSTRAINT tr_lease_kinds CHECK ((close_kind IS NULL OR close_kind IN ('auditor', 'operator'))
    AND (drained_by IS NULL OR drained_by IN ('owner', 'auditor'))),
  -- No draining lease lacks F, and F is after the expiry it was set from.
  CONSTRAINT tr_lease_fence CHECK (state = 'open' OR (fence_time IS NOT NULL AND drained_by IS NOT NULL)),
  CONSTRAINT tr_lease_fence_after CHECK (fence_time IS NULL OR fence_time >= expiry),
  CONSTRAINT tr_lease_boundary CHECK ((boundary_seq IS NULL) = (boundary_publish_time IS NULL)
    AND (boundary_seq IS NULL OR state != 'open')),
  CONSTRAINT tr_lease_closed CHECK ((state = 'closed') = (closed_at IS NOT NULL)
    AND (closed_at IS NULL) = (close_kind IS NULL)),
  CONSTRAINT tr_lease_room CHECK (consumed >= 0 AND consumed <= allocation),
  CONSTRAINT tr_lease_accounted CHECK (allocation = granted + shortfall_total + door_raised - returned
    AND shortfall_total >= 0 AND door_raised >= 0 AND returned >= 0 AND fault_usage >= 0),
) PRIMARY KEY (workspace_id, lease_id),
  ROW DELETION POLICY (OLDER_THAN(retire_at, INTERVAL 7 DAY));

-- The auditor's scan for expired open leases. A lease changes state twice,
-- so the index is not written by renewals.
CREATE INDEX tr_lease_by_state ON tr_lease (state);

-- The open leases a node owns (fastpathctl node): a node marked leaving
-- stops once it owns none, so a deploy loses no lease.
CREATE INDEX tr_lease_by_owner ON tr_lease (owner_node, state);

-- A lease by its ID alone. An authorization names its lease but not the
-- workspace, and the answer for an authorization (§4.9) is looked up from
-- its ID: this finds the lease's workspace, and with it the lease's packs.
-- Lease IDs are random, and unique across workspaces.
CREATE UNIQUE INDEX tr_lease_by_id ON tr_lease (lease_id);

-- The leases by state and retirement (docs/design/fast-admission-terminals.md,
-- section 4.1). A lease is retired only once its packs are done and no open
-- authorization names it, which neither its close nor its last pack's mark
-- comes back to check, so the auditor's retirement sweep seeks (closed, not
-- retired) here each minute; a retired lease's entry sorts after those, and
-- the seek does not read it.
CREATE INDEX tr_lease_by_retirement ON tr_lease (state, retire_at);

-- The earliest admission a lease still takes (section 4.1): an authorization
-- whose created_at is before it is not written under this lease. The census
-- that asks whether an open row was admitted before a time sets it, in the
-- transaction that looks, so a row it did not see cannot be written after
-- it looked. NULL until a census sets it, and it only rises. Added to the
-- table after it was first applied.
ALTER TABLE tr_lease ADD COLUMN admit_floor TIMESTAMP;

-- When the lease was granted, Spanner's time (§4.8, Retention): a refill
-- refuses a lease older than 31 days less a margin, or one without it. Added
-- in two statements so leases that already exist keep NULL, while later grants
-- take the default without naming the column.
ALTER TABLE tr_lease ADD COLUMN granted_at TIMESTAMP;
ALTER TABLE tr_lease ALTER COLUMN granted_at SET DEFAULT (CURRENT_TIMESTAMP());

-- The allocation per donor shard (§4.2). The spike's choice of form: a row
-- per donor, so each of the three writers' arithmetic is one conditional
-- statement. Donors are in ascending shard order, the first the lowest:
-- bookings take from the first donor first, returns from the last.
CREATE TABLE tr_lease_donor (
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  credit_shard INT64 NOT NULL,
  allocation INT64 NOT NULL,
  consumed INT64 NOT NULL DEFAULT (0),
  CONSTRAINT tr_lease_donor_room CHECK (consumed >= 0 AND consumed <= allocation),
) PRIMARY KEY (workspace_id, lease_id, credit_shard),
  INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE;

-- The stored open holds (§4.8), a row for each hold the log has shown: its
-- estimate, its latest valid snapshot and its deadline. The auditor's commit
-- inserts and updates them, and deletes a hold's row in the commit that
-- stores its winner. reap_basis keeps what a member that takes over needs to
-- build a reap's full record (§4.9): the first heartbeat record's fields,
-- which Pub/Sub does not deliver again once acknowledged. boot_binding is a
-- listed hold's, from its hand-off chunk, which its disposition needs
-- (§4.9) when it has no heartbeat, and so no basis.
CREATE TABLE tr_lease_hold (
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  authorization_id STRING(64) NOT NULL,
  estimate INT64 NOT NULL,
  deadline TIMESTAMP NOT NULL,
  -- The row came from a hand-off's list, not a heartbeat.
  listed BOOL NOT NULL DEFAULT (FALSE),
  snapshot_seq INT64,
  snapshot_hash BYTES(32),
  snapshot_usage BYTES(MAX),
  running_charge INT64,
  snapshot_owner_seq INT64,
  reap_basis BYTES(MAX),
  boot_binding BYTES(MAX),
  CONSTRAINT tr_lease_hold_snapshot CHECK ((snapshot_seq IS NULL) = (running_charge IS NULL)),
) PRIMARY KEY (workspace_id, lease_id, authorization_id),
  INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE;

-- A stream's spend ceiling, when above its estimate
-- (docs/design/fast-admission-streams.md section 12): a reap of the hold
-- charges its running charge up to it, and what passes the estimate raises
-- the lease. NULL for every other hold. Added to the table after it was
-- first applied, and nullable, so a row from before reads as one with none.
ALTER TABLE tr_lease_hold ADD COLUMN ceiling INT64;

-- The chunks of a forced exit's hand-off (§4.2) that the auditor has applied
-- and whose manifest it has not, each the chunk's holds as its record listed
-- them (opaque here). A member that takes the lease over mid-hand-off reads
-- them, so the manifest can still find every chunk it names and check their
-- digest (§4.8); Pub/Sub does not deliver a record again once acknowledged.
-- The commit that applies the manifest, or stores S, deletes them.
CREATE TABLE tr_lease_handoff (
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  chunk_seq INT64 NOT NULL,
  holds BYTES(MAX) NOT NULL,
) PRIMARY KEY (workspace_id, lease_id, chunk_seq),
  INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE;

-- The winners (§4.8), one pack per lease per commit that has any, each winner
-- with its pending work, refunds and zero charges included. A pack goes only with its
-- lease's row, which is kept seven days after the lease has closed with no
-- pack's work pending: so while the row is kept, every pack is, and an
-- authorization none of them names had no winner (§4.9).
CREATE TABLE tr_lease_winners (
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  commit_version INT64 NOT NULL,
  pack BYTES(MAX) NOT NULL,
  winner_count INT64 NOT NULL,
  work_done_at TIMESTAMP,
) PRIMARY KEY (workspace_id, lease_id, commit_version),
  INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE;

-- Packs with work pending, for the sweep over closed leases.
CREATE INDEX tr_lease_winners_by_work ON tr_lease_winners (work_done_at);

-- The drain log (§4.5): terminals the front doors append once a lease drains
-- or its owner is gone, and the auditor's reaps. A record's ID is minted by
-- whoever appends it and reused on that append's retries. Rows are read in
-- the order of their commit, then their ID, since two appends can share a
-- commit timestamp. door_raise is the raise the append or the reap made
-- (§4.2): only an authorization's first row in the lease raises it.
CREATE TABLE tr_lease_drain (
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  authorization_id STRING(64) NOT NULL,
  record_id STRING(64) NOT NULL,
  kind STRING(16) NOT NULL,
  charge INT64 NOT NULL,
  estimate INT64 NOT NULL,
  door_raise INT64 NOT NULL DEFAULT (0),
  record_digest BYTES(32),
  money BYTES(MAX) NOT NULL,
  -- A reap names the heartbeat record its charge came from.
  snapshot_owner_seq INT64,
  -- The event that caused the append, for the spike's traces (spike plan §6).
  cause STRING(160) NOT NULL,
  commit_ts TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
  CONSTRAINT tr_lease_drain_kind CHECK (kind IN ('settle', 'refund', 'reap')),
) PRIMARY KEY (workspace_id, lease_id, authorization_id, record_id),
  INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE;

-- Where a settle came from, its route and wire, the drain or the edge, and
-- when its full record was published: from when the front door began to when
-- Pub/Sub acknowledged it, which bounds the archive files it can be in
-- (docs/design/fast-admission-terminals.md, section 4.3). A settle's alone,
-- and NULL on one appended without a full record. No index stores them: a
-- row's few readers take them from the row. Added to the table after it was
-- first applied, as are the staged record's origins below.
ALTER TABLE tr_lease_drain ADD COLUMN origin STRING(32);
ALTER TABLE tr_lease_drain ADD COLUMN publish_began TIMESTAMP;
ALTER TABLE tr_lease_drain ADD COLUMN publish_acked TIMESTAMP;

CREATE INDEX tr_lease_drain_by_commit ON tr_lease_drain (workspace_id, lease_id, commit_ts, record_id)
  STORING (kind, charge, estimate, door_raise, record_digest, money, snapshot_owner_seq, cause),
  INTERLEAVE IN tr_lease;

-- The records the pending work writes (§4.9): a settle's or a reap's
-- generation record, and any other end's disposition record. An activity
-- record is one of a release that wrote a settle's twice. Keyed by
-- authorization, so writing one twice leaves one row. A row stays for 30
-- days, as a rule longer than its lease.
CREATE TABLE tr_lease_record (
  authorization_id STRING(64) NOT NULL,
  kind STRING(16) NOT NULL,
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  outcome STRING(16) NOT NULL,
  -- NULL when the cost is not known; never zero in its place.
  cost INT64,
  winner_digest BYTES(32),
  boot_binding BYTES(MAX),
  body BYTES(MAX) NOT NULL,
  CONSTRAINT tr_lease_record_kind CHECK (kind IN ('generation', 'activity', 'disposition')),
  CONSTRAINT tr_lease_record_outcome CHECK (outcome IN ('settled', 'refunded', 'reaped_snapshot', 'released')),
) PRIMARY KEY (authorization_id, kind);

-- When a row was written, of any release, and for a row from before this
-- column, when it was added; 30 days later the row goes, as the authorization
-- that it is of does (docs/design/fast-admission-records.md, section 3).
ALTER TABLE tr_lease_record ADD COLUMN written_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP());
ALTER TABLE tr_lease_record ADD ROW DELETION POLICY (OLDER_THAN(written_at, INTERVAL 30 DAY));

-- Full records, staged until their pack's work is done (design §4.9), keyed
-- by authorization and digest: the pending work joins on both, never on the
-- authorization alone. Its writes are tagged and counted apart.
CREATE TABLE tr_lease_staged (
  authorization_id STRING(64) NOT NULL,
  record_digest BYTES(32) NOT NULL,
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  body BYTES(MAX) NOT NULL,
  message_id STRING(128) NOT NULL,
  publish_time TIMESTAMP NOT NULL,
) PRIMARY KEY (authorization_id, record_digest);

-- The origins of every message that carried this record, which the stager
-- merges (section 4.3): the same settle makes the same bytes on every path.
ALTER TABLE tr_lease_staged ADD COLUMN origins ARRAY<STRING(32)>;

CREATE INDEX tr_lease_staged_by_lease ON tr_lease_staged (workspace_id, lease_id);

-- The winners the auditor could not write to their rows (section 4.4): a
-- record that cannot be read or is not its row's, or a row that is missing, not
-- as it was written, or settled otherwise; and those it wrote but for the usage
-- of a key with no counters. One whose rows Spanner refuses is not here: it waits
-- in its pack. authorization_id is the lease's id for it, which the pack has, and
-- not its row's. winner is the pack's entry, with its digest, origin and publish
-- interval, and record the staged record, which every entry has. searched_to is
-- not used. Not a child of the lease, so it does not expire with it, and no policy
-- deletes a row: the transaction that settles the authorization does, or a
-- person. Empty while all is well, and as large as what went wrong otherwise, so
-- it is read a page at a time, by key.
CREATE TABLE tr_lease_quarantine (
  authorization_id STRING(64) NOT NULL,
  workspace_id STRING(64) NOT NULL,
  lease_id STRING(32) NOT NULL,
  reason STRING(32) NOT NULL,
  winner BYTES(MAX) NOT NULL,
  record BYTES(MAX),
  searched_to STRING(1024),
  quarantined_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
) PRIMARY KEY (authorization_id);

-- The checks that follow the settles the auditor wrote (section 4.5), for the
-- control plane's drain to make (services/settle_followup_drain.py in
-- src/trusted_router). Each batch that asks for a row's checks adds one to its
-- generation.
--
-- A workspace has one row, with key_hash and spend_window empty and window_start
-- the epoch. It asks for a milestone while called_at is set: to the latest
-- settle's time, with its model and provider; and for a refill check while
-- refill_generation is: to the generation of the last batch with a settle that
-- charged. It is never deleted, so no generation comes again.
--
-- A key has a row for each window instance its usage was booked in, for its
-- budget check: total is the most it was found to have used there until alerted,
-- which says that its owner was told, by the check or by the settle path, with
-- what the one that told last had read. It outlives the instance, so that
-- no one is told twice, and goes forty days after the instance began, though not
-- while its check is still to be made.
--
-- due_at is when a worker may next take the row, NULL once there is nothing to
-- check, and pending_since when that was first asked for. A claim writes
-- claim_id, new each time, and when it runs out (claimed_until). The index has
-- the pending rows alone.
CREATE TABLE tr_settle_followup (
  workspace_id STRING(64) NOT NULL,
  key_hash STRING(64) NOT NULL,
  spend_window STRING(8) NOT NULL,
  window_start TIMESTAMP NOT NULL,
  generation INT64 NOT NULL,
  due_at TIMESTAMP,
  pending_since TIMESTAMP,
  claim_id STRING(32),
  claimed_until TIMESTAMP,
  refill_generation INT64,
  model STRING(200),
  provider STRING(100),
  called_at TIMESTAMP,
  total INT64,
  alerted BOOL NOT NULL DEFAULT (FALSE),
  expires_at TIMESTAMP AS (
    IF(key_hash = '' OR due_at IS NOT NULL OR window_start >= TIMESTAMP '9999-01-01 00:00:00+00', NULL,
      TIMESTAMP_ADD(window_start, INTERVAL 40 DAY))
  ) STORED,
  due_shard INT64 NOT NULL AS (
    MOD(MOD(FARM_FINGERPRINT(CONCAT(workspace_id, '#', key_hash)), 16) + 16, 16)
  ) STORED,
  CONSTRAINT tr_settle_followup_kind CHECK ((key_hash = '') = (spend_window = '')
    AND spend_window IN ('', 'daily', 'weekly', 'monthly') AND (key_hash = '') = (total IS NULL)),
) PRIMARY KEY (workspace_id, key_hash, spend_window, window_start),
  ROW DELETION POLICY (OLDER_THAN(expires_at, INTERVAL 0 DAY));

CREATE NULL_FILTERED INDEX tr_settle_followup_by_due ON tr_settle_followup (due_shard, due_at) STORING (claimed_until);

-- The workspaces the fast path may grant leases for: the production
-- rollout's switch (docs/design/fast-admission-production-rollout.md, W1).
-- A workspace with no row, or not enabled, is granted none. Disabling one
-- revokes its open leases in the same transaction (Store.SetWorkspace), so
-- they take no renewal, expire and drain; what they admitted still settles.
CREATE TABLE tr_fastpath_workspace (
  workspace_id STRING(64) NOT NULL,
  enabled BOOL NOT NULL,
  changed_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
) PRIMARY KEY (workspace_id);

-- Membership (spike plan §4): each node writes its row every second. A node
-- is live while its heartbeat is younger than three seconds, both times
-- Spanner's. Each start of the node takes the next epoch, which its leases
-- carry as owner_epoch.
CREATE TABLE tr_fastpath_member (
  address STRING(256) NOT NULL,
  epoch INT64 NOT NULL,
  roles ARRAY<STRING(16)> NOT NULL,
  state STRING(16) NOT NULL,
  started_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
  heartbeat_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
  CONSTRAINT tr_fastpath_member_state CHECK (state IN ('serving', 'leaving', 'withdrawn')),
) PRIMARY KEY (address);

-- Who decides an authorization at the edge
-- (docs/design/fast-admission-e2-decide.md, §9; fastpathctl decide,
-- docs/runbooks/fastpath-turn-off.md): a workspace's edge nodes of a cloud
-- may answer its authorizations for a region themselves only while its row
-- here says so. A workspace with no row decides nowhere, and the table
-- starts empty, so nobody decides; nothing reads it yet but fastpathctl.
-- The switch, tr_fastpath_workspace, stays the one switch: this only
-- chooses who decides for a workspace it enables, and disabling a
-- workspace leaves its rows here as they are.
CREATE TABLE tr_fastpath_edge_decide (
  workspace_id STRING(64) NOT NULL,
  -- The edge plane's cloud: gcp.
  cloud STRING(16) NOT NULL,
  -- The region an authorization is for, as the gateway chooses it from
  -- the request.
  region STRING(32) NOT NULL,
  decide BOOL NOT NULL,
  changed_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
) PRIMARY KEY (workspace_id, cloud, region);

-- Holds (docs/design/fast-admission-widening.md, section 5.6): whom the
-- enabler must not turn on, and whether it may write at all. A workspace's
-- row is written with the switch by every stop but the enabler's
-- (Store.SetWorkspace off, with its caller's reason: operator or watch),
-- by fastpathctl hold-backfill (backfill) and by enabler resume's backfill
-- since the pause (paused); enable and release remove it. Three rows are
-- no workspace's, since a workspace's id begins with a letter or digit:
-- '*', the fleet hold disable-all writes (kill), which release-all
-- removes; '#pause', enabler pause's (pause), which only enabler resume
-- removes; and '#armed', enabler arm's (armed), which nothing removes.
-- held_at is the commit timestamp of the write that held, the switch's
-- clock. Nothing reads it yet but fastpathctl.
CREATE TABLE tr_fastpath_workspace_hold (
  workspace_id STRING(64) NOT NULL,
  reason STRING(16) NOT NULL,
  -- What the stop said of itself: a watch's tripped ceilings.
  detail STRING(MAX),
  held_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
  CONSTRAINT tr_fastpath_workspace_hold_reason CHECK (reason IN ('operator', 'watch', 'backfill', 'paused',
  'kill', 'pause', 'armed')),
  CONSTRAINT tr_fastpath_workspace_hold_rows CHECK ((workspace_id = '*') = (reason = 'kill')
  AND (workspace_id = '#pause') = (reason = 'pause') AND (workspace_id = '#armed') = (reason = 'armed')),
) PRIMARY KEY (workspace_id);

-- A row per fastpathctl disable-all made while the fleet hold stands, its
-- key the kill's commit timestamp, which is also the changed_at of every
-- switch row that kill turned off (section 5.6); release-all removes them
-- all with the fleet hold. enabler resume reads them to leave exactly the
-- rows a kill stopped to that kill.
CREATE TABLE tr_fastpath_kill (
  kill_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
) PRIMARY KEY (kill_at);
