#!/usr/bin/env bash
# Apply the fast admission service's own tables and indexes
# (docs/design/fast-admission-production-rollout.md, W4), statement for
# statement as fastpath/schema/fastpath.sql has them; a Go test,
# fastpath/schema/migration_test.go, holds the two equal. The production
# tables and indexes fastpath.sql copies for the emulator (tr_credit_balance,
# tr_key_limit, tr_reservation and its indexes, tr_entities,
# tr_gateway_authorization) are production's own (migrate_typed_counters.sh,
# infra.sh, migrate_request_retention.sh, migrate_spend_lease.sh), and this
# leaves them as they are.
#
# Idempotent: every table, index and later column is guarded by an
# INFORMATION_SCHEMA existence check, and every index is checked read-write
# on every run. On
# a database that has none of them the tables are new and empty: nothing
# reads or writes them until a fast path node runs, and none admits for a
# workspace the switch, tr_fastpath_workspace, does not enable.
# tr_fastpath_edge_decide, empty, has no workspace decide at the edge.
# tr_fastpath_workspace_hold and tr_fastpath_kill, empty, hold nobody: only
# the enabler reads them, which writes nothing until an operator arms it
# (docs/design/fast-admission-widening.md, section 5.6). The holds that
# rows disabled before them need are data, not schema: fastpathctl
# hold-backfill writes them, an operator's step, never this job's.
#
# A check that cannot read the schema fails the run, rather than being taken
# for an object that is not there.
#
# Each statement is its own schema update, as in the other migrations: the
# conformance extractor (tests/conformance/spanner_schema_source.py) reads
# one statement per dispatch. So on a database that has none of them each
# index is added to a table made by an earlier update: thirty-three updates,
# each waited on, and eight of them index builds, which add schema versions
# Spanner keeps and throttles on, and whose version changes can abort a
# transaction in flight, which its client retries. On a database whose
# tables are in use, an index added since (tr_lease_by_retirement) is built
# over the leases that exist, and a column added since is nullable with no
# default, which writes no row, but tr_lease_record.written_at, whose default
# Spanner writes to the rows that exist. Reruns apply nothing.
#
# A database whose table predates a column gets it from the same check on
# its next run. Such a column is nullable and has no default, so it needs no
# backfill, but for written_at above. One of them is tr_lease_hold.ceiling, a stream's spend ceiling
# (docs/design/fast-admission-streams.md section 12.4, PR 2), which every
# auditor and owner of that release reads and writes, so it is applied
# before any of them is deployed.
#
# Usage:
#   SPANNER_INSTANCE_ID=... SPANNER_DATABASE_ID=... [GCP_PROJECT_ID=...] \
#     scripts/deploy/migrate_fastpath.sh
set -euo pipefail

INSTANCE="${SPANNER_INSTANCE_ID:?set SPANNER_INSTANCE_ID}"
DATABASE="${SPANNER_DATABASE_ID:?set SPANNER_DATABASE_ID}"
PROJECT_ARG=()
[ -n "${GCP_PROJECT_ID:-}" ] && PROJECT_ARG=(--project "${GCP_PROJECT_ID}")

log() { printf '%s %s\n' "[migrate_fastpath]" "$*"; }

SCHEMA_PRESENCE=""
if [ "${TR_BATCH_SCHEMA_CHECKS:-}" = true ]; then
  SCHEMA_PRESENCE="$(python3 "$(dirname "${BASH_SOURCE[0]}")/schema_presence.py" \
    "$DATABASE" "$INSTANCE" "${GCP_PROJECT_ID:-}" tr_lease tr_lease_donor tr_lease_hold tr_lease_handoff tr_lease_winners \
  tr_lease_drain tr_lease_record tr_lease_staged tr_lease_quarantine tr_settle_followup tr_fastpath_workspace \
    tr_fastpath_member tr_fastpath_edge_decide tr_fastpath_workspace_hold tr_fastpath_kill)" || SCHEMA_PRESENCE=""
fi

table_exists() {
  [[ "$SCHEMA_PRESENCE" == *"|$1|"* ]] && return 0
  local name="$1" n
  n=$(gcloud spanner databases execute-sql "$DATABASE" \
        --instance="$INSTANCE" "${PROJECT_ARG[@]}" \
        --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE table_schema='' AND table_name='${name}'" \
        --format='value(rows[0])') || exit $?
  [ "${n:-0}" != "0" ]
}

index_exists() {
  local name="$1" n
  n=$(gcloud spanner databases execute-sql "$DATABASE" \
        --instance="$INSTANCE" "${PROJECT_ARG[@]}" \
        --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE table_schema='' AND index_name='${name}'" \
        --format='value(rows[0])') || exit $?
  [ "${n:-0}" != "0" ]
}

apply_ddl() {
  SCHEMA_PRESENCE=""
  log "applying: $1"
  gcloud spanner databases ddl update "$DATABASE" \
    --instance="$INSTANCE" "${PROJECT_ARG[@]}" --ddl="$1"
}

column_exists() {
  [[ "$SCHEMA_PRESENCE" == *"|$1.$2|"* ]] && return 0
  local table="$1" column="$2" n
  n=$(gcloud spanner databases execute-sql "$DATABASE" \
        --instance="$INSTANCE" "${PROJECT_ARG[@]}" \
        --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE table_schema='' AND table_name='${table}' AND column_name='${column}'" \
        --format='value(rows[0])') || exit $?
  [ "${n:-0}" != "0" ]
}

column_has_default() {
  local table="$1" column="$2" n
  n=$(gcloud spanner databases execute-sql "$DATABASE" \
        --instance="$INSTANCE" "${PROJECT_ARG[@]}" \
        --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE table_schema='' AND table_name='${table}' AND column_name='${column}' AND column_default IS NOT NULL" \
        --format='value(rows[0])') || exit $?
  [ "${n:-0}" != "0" ]
}

deletion_policy() {
  gcloud spanner databases execute-sql "$DATABASE" \
    --instance="$INSTANCE" "${PROJECT_ARG[@]}" \
    --sql="SELECT COALESCE(ROW_DELETION_POLICY_EXPRESSION, 'none') FROM INFORMATION_SCHEMA.TABLES WHERE table_schema='' AND table_name='$1'" \
    --format='value(rows[0])'
}

wait_index_read_write() {
  local name="$1" state=""
  for _ in $(seq 1 360); do
    state=$(gcloud spanner databases execute-sql "$DATABASE" \
      --instance="$INSTANCE" "${PROJECT_ARG[@]}" \
      --sql="SELECT INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES
             WHERE table_schema='' AND index_name='${name}'" \
      --format='value(rows[0])') || exit $?
    if [ "$state" = "READ_WRITE" ]; then
      log "${name} is read-write"
      return 0
    fi
    log "waiting for ${name} backfill (state=${state:-unknown})"
    sleep 5
  done
  log "timed out waiting for ${name} to become read-write"
  return 1
}

if table_exists tr_lease; then
  log "tr_lease: already present"
else
  apply_ddl "CREATE TABLE tr_lease (
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    region STRING(32) NOT NULL,
    workspace_shard INT64 NOT NULL,
    owner_node STRING(128) NOT NULL,
    owner_epoch INT64 NOT NULL,
    state STRING(16) NOT NULL,
    granted INT64 NOT NULL,
    allocation INT64 NOT NULL,
    consumed INT64 NOT NULL DEFAULT (0),
    shortfall_total INT64 NOT NULL DEFAULT (0),
    door_raised INT64 NOT NULL DEFAULT (0),
    returned INT64 NOT NULL DEFAULT (0),
    fault_usage INT64 NOT NULL DEFAULT (0),
    expiry TIMESTAMP NOT NULL,
    revoked BOOL NOT NULL DEFAULT (FALSE),
    revoked_at TIMESTAMP,
    key_status_version INT64 NOT NULL,
    commit_version INT64 NOT NULL DEFAULT (0),
    applied_seq INT64 NOT NULL DEFAULT (0),
    last_tick INT64 NOT NULL DEFAULT (0),
    audit_osum INT64 NOT NULL DEFAULT (0),
    holds_listed_seq INT64,
    audit_fault_seq INT64,
    gap_seq INT64,
    fence_time TIMESTAMP,
    boundary_seq INT64,
    boundary_publish_time TIMESTAMP,
    drained_by STRING(16),
    closed_at TIMESTAMP,
    close_kind STRING(16),
    retire_at TIMESTAMP,
    CONSTRAINT tr_lease_state CHECK (state IN ('open', 'draining', 'closed')),
    CONSTRAINT tr_lease_kinds CHECK ((close_kind IS NULL OR close_kind IN ('auditor', 'operator'))
    AND (drained_by IS NULL OR drained_by IN ('owner', 'auditor'))),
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
    ROW DELETION POLICY (OLDER_THAN(retire_at, INTERVAL 7 DAY))"
  log "tr_lease: created"
fi

if index_exists tr_lease_by_state; then
  log "tr_lease_by_state: already present"
else
  apply_ddl "CREATE INDEX tr_lease_by_state ON tr_lease (state)"
  log "tr_lease_by_state: created"
fi
wait_index_read_write tr_lease_by_state

if index_exists tr_lease_by_owner; then
  log "tr_lease_by_owner: already present"
else
  apply_ddl "CREATE INDEX tr_lease_by_owner ON tr_lease (owner_node, state)"
  log "tr_lease_by_owner: created"
fi
wait_index_read_write tr_lease_by_owner

if index_exists tr_lease_by_id; then
  log "tr_lease_by_id: already present"
else
  apply_ddl "CREATE UNIQUE INDEX tr_lease_by_id ON tr_lease (lease_id)"
  log "tr_lease_by_id: created"
fi
wait_index_read_write tr_lease_by_id

# docs/design/fast-admission-terminals.md, section 4.1: the auditor's
# retirement sweep lists the closed leases not yet retired by a seek on
# (state = 'closed', retire_at IS NULL), and the rotation runbook lists every
# lease not yet retired the same way, a state at a time. No column is
# derived for it: a stored generated column would rewrite every lease.
if index_exists tr_lease_by_retirement; then
  log "tr_lease_by_retirement: already present"
else
  apply_ddl "CREATE INDEX tr_lease_by_retirement ON tr_lease (state, retire_at)"
  log "tr_lease_by_retirement: created"
fi
wait_index_read_write tr_lease_by_retirement

# Section 4.1: the earliest admission a lease still takes. The census that
# asks whether an open row was admitted before a time sets it in the
# transaction that looks, and a leased insert reads it with retire_at, so a
# row the census did not see cannot be written after it looked. Nullable,
# no default: no lease's row is written by adding it.
if column_exists tr_lease admit_floor; then
  log "tr_lease.admit_floor: already present"
else
  apply_ddl "ALTER TABLE tr_lease ADD COLUMN admit_floor TIMESTAMP"
  log "tr_lease.admit_floor: added"
fi

# Section 4.8 (Retention): when the lease was granted, Spanner's time. Added in
# two statements so existing leases keep NULL, which a refill refuses, while
# later inserts take CURRENT_TIMESTAMP() without naming the column.
if column_exists tr_lease granted_at; then
  log "tr_lease.granted_at: already present"
else
  apply_ddl "ALTER TABLE tr_lease ADD COLUMN granted_at TIMESTAMP"
  log "tr_lease.granted_at: added"
fi

if column_has_default tr_lease granted_at; then
  log "tr_lease.granted_at default: already set"
else
  apply_ddl "ALTER TABLE tr_lease ALTER COLUMN granted_at SET DEFAULT (CURRENT_TIMESTAMP())"
  log "tr_lease.granted_at default: set"
fi

if table_exists tr_lease_donor; then
  log "tr_lease_donor: already present"
else
  apply_ddl "CREATE TABLE tr_lease_donor (
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    credit_shard INT64 NOT NULL,
    allocation INT64 NOT NULL,
    consumed INT64 NOT NULL DEFAULT (0),
    CONSTRAINT tr_lease_donor_room CHECK (consumed >= 0 AND consumed <= allocation),
    ) PRIMARY KEY (workspace_id, lease_id, credit_shard),
    INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE"
  log "tr_lease_donor: created"
fi

if table_exists tr_lease_hold; then
  log "tr_lease_hold: already present"
else
  apply_ddl "CREATE TABLE tr_lease_hold (
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    authorization_id STRING(64) NOT NULL,
    estimate INT64 NOT NULL,
    deadline TIMESTAMP NOT NULL,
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
    INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE"
  log "tr_lease_hold: created"
fi

if column_exists tr_lease_hold ceiling; then
  log "tr_lease_hold.ceiling: already present"
else
  apply_ddl "ALTER TABLE tr_lease_hold ADD COLUMN ceiling INT64"
  log "tr_lease_hold.ceiling: added"
fi

if table_exists tr_lease_handoff; then
  log "tr_lease_handoff: already present"
else
  apply_ddl "CREATE TABLE tr_lease_handoff (
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    chunk_seq INT64 NOT NULL,
    holds BYTES(MAX) NOT NULL,
    ) PRIMARY KEY (workspace_id, lease_id, chunk_seq),
    INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE"
  log "tr_lease_handoff: created"
fi

if table_exists tr_lease_winners; then
  log "tr_lease_winners: already present"
else
  apply_ddl "CREATE TABLE tr_lease_winners (
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    commit_version INT64 NOT NULL,
    pack BYTES(MAX) NOT NULL,
    winner_count INT64 NOT NULL,
    work_done_at TIMESTAMP,
    ) PRIMARY KEY (workspace_id, lease_id, commit_version),
    INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE"
  log "tr_lease_winners: created"
fi

if index_exists tr_lease_winners_by_work; then
  log "tr_lease_winners_by_work: already present"
else
  apply_ddl "CREATE INDEX tr_lease_winners_by_work ON tr_lease_winners (work_done_at)"
  log "tr_lease_winners_by_work: created"
fi
wait_index_read_write tr_lease_winners_by_work

if table_exists tr_lease_drain; then
  log "tr_lease_drain: already present"
else
  apply_ddl "CREATE TABLE tr_lease_drain (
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
    snapshot_owner_seq INT64,
    cause STRING(160) NOT NULL,
    commit_ts TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    CONSTRAINT tr_lease_drain_kind CHECK (kind IN ('settle', 'refund', 'reap')),
    ) PRIMARY KEY (workspace_id, lease_id, authorization_id, record_id),
    INTERLEAVE IN PARENT tr_lease ON DELETE CASCADE"
  log "tr_lease_drain: created"
fi

# docs/design/fast-admission-terminals.md, section 4.3: where a settle came
# from, and when its full record was published: from when the front door began
# to when Pub/Sub acknowledged it, which bounds the archive files it can be
# in. They go beside the record's digest, as on the owner's terminal. No
# index stores them: a row's few readers take them from the row.
if column_exists tr_lease_drain origin; then
  log "tr_lease_drain.origin: already present"
else
  apply_ddl "ALTER TABLE tr_lease_drain ADD COLUMN origin STRING(32)"
  log "tr_lease_drain.origin: added"
fi
if column_exists tr_lease_drain publish_began; then
  log "tr_lease_drain.publish_began: already present"
else
  apply_ddl "ALTER TABLE tr_lease_drain ADD COLUMN publish_began TIMESTAMP"
  log "tr_lease_drain.publish_began: added"
fi
if column_exists tr_lease_drain publish_acked; then
  log "tr_lease_drain.publish_acked: already present"
else
  apply_ddl "ALTER TABLE tr_lease_drain ADD COLUMN publish_acked TIMESTAMP"
  log "tr_lease_drain.publish_acked: added"
fi

if index_exists tr_lease_drain_by_commit; then
  log "tr_lease_drain_by_commit: already present"
else
  apply_ddl "CREATE INDEX tr_lease_drain_by_commit ON tr_lease_drain (workspace_id, lease_id, commit_ts, record_id)
    STORING (kind, charge, estimate, door_raise, record_digest, money, snapshot_owner_seq, cause),
    INTERLEAVE IN tr_lease"
  log "tr_lease_drain_by_commit: created"
fi
wait_index_read_write tr_lease_drain_by_commit

if table_exists tr_lease_record; then
  log "tr_lease_record: already present"
else
  apply_ddl "CREATE TABLE tr_lease_record (
    authorization_id STRING(64) NOT NULL,
    kind STRING(16) NOT NULL,
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    outcome STRING(16) NOT NULL,
    cost INT64,
    winner_digest BYTES(32),
    boot_binding BYTES(MAX),
    body BYTES(MAX) NOT NULL,
    CONSTRAINT tr_lease_record_kind CHECK (kind IN ('generation', 'activity', 'disposition')),
    CONSTRAINT tr_lease_record_outcome CHECK (outcome IN ('settled', 'refunded', 'reaped_snapshot', 'released')),
    ) PRIMARY KEY (authorization_id, kind)"
  log "tr_lease_record: created"
fi

# docs/design/fast-admission-records.md, section 3: a row goes 30 days after it
# was written. The default dates the rows of every release, and Spanner gives it
# to the rows that are there as it adds the column, which it does in the
# background while the table is in use.
if column_exists tr_lease_record written_at; then
  log "tr_lease_record.written_at: already present"
else
  apply_ddl "ALTER TABLE tr_lease_record ADD COLUMN written_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP())"
  log "tr_lease_record.written_at: added"
fi
policy="$(deletion_policy tr_lease_record)" || exit $?
case "$(printf '%s' "$policy" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')" in
  "older_than(written_at,interval30day)")
    log "tr_lease_record: its deletion policy is already set" ;;
  none)
    apply_ddl "ALTER TABLE tr_lease_record ADD ROW DELETION POLICY (OLDER_THAN(written_at, INTERVAL 30 DAY))"
    log "tr_lease_record: deletion policy set" ;;
  *)
    log "refusing: tr_lease_record has another deletion policy, or none that could be read: '$policy'"
    exit 1 ;;
esac

if table_exists tr_lease_staged; then
  log "tr_lease_staged: already present"
else
  apply_ddl "CREATE TABLE tr_lease_staged (
    authorization_id STRING(64) NOT NULL,
    record_digest BYTES(32) NOT NULL,
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    body BYTES(MAX) NOT NULL,
    message_id STRING(128) NOT NULL,
    publish_time TIMESTAMP NOT NULL,
    ) PRIMARY KEY (authorization_id, record_digest)"
  log "tr_lease_staged: created"
fi

# Section 4.3: the origins of every message that carried this record, which
# the stager merges.
if column_exists tr_lease_staged origins; then
  log "tr_lease_staged.origins: already present"
else
  apply_ddl "ALTER TABLE tr_lease_staged ADD COLUMN origins ARRAY<STRING(32)>"
  log "tr_lease_staged.origins: added"
fi

if index_exists tr_lease_staged_by_lease; then
  log "tr_lease_staged_by_lease: already present"
else
  apply_ddl "CREATE INDEX tr_lease_staged_by_lease ON tr_lease_staged (workspace_id, lease_id)"
  log "tr_lease_staged_by_lease: created"
fi
wait_index_read_write tr_lease_staged_by_lease

# Section 4.4: the winners the auditor could not write to their rows, for a
# person. Not a child of the lease, so it does not expire with it, and no
# policy deletes a row: what settles the authorization does. searched_to is
# not used.
if table_exists tr_lease_quarantine; then
  log "tr_lease_quarantine: already present"
else
  apply_ddl "CREATE TABLE tr_lease_quarantine (
    authorization_id STRING(64) NOT NULL,
    workspace_id STRING(64) NOT NULL,
    lease_id STRING(32) NOT NULL,
    reason STRING(32) NOT NULL,
    winner BYTES(MAX) NOT NULL,
    record BYTES(MAX),
    searched_to STRING(1024),
    quarantined_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    ) PRIMARY KEY (authorization_id)"
  log "tr_lease_quarantine: created"
fi

# Section 4.5: the checks that follow the settles the auditor wrote, for the
# control plane's drain: a workspace's refill check and milestone, and each
# key's budget check. Only the rows still to be checked are in the index.
if table_exists tr_settle_followup; then
  log "tr_settle_followup: already present"
else
  apply_ddl "CREATE TABLE tr_settle_followup (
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
    ROW DELETION POLICY (OLDER_THAN(expires_at, INTERVAL 0 DAY))"
  log "tr_settle_followup: created"
fi

if index_exists tr_settle_followup_by_due; then
  log "tr_settle_followup_by_due: already present"
else
  apply_ddl "CREATE NULL_FILTERED INDEX tr_settle_followup_by_due ON tr_settle_followup (due_shard, due_at) STORING (claimed_until)"
  log "tr_settle_followup_by_due: created"
fi
wait_index_read_write tr_settle_followup_by_due

if table_exists tr_fastpath_workspace; then
  log "tr_fastpath_workspace: already present"
else
  apply_ddl "CREATE TABLE tr_fastpath_workspace (
    workspace_id STRING(64) NOT NULL,
    enabled BOOL NOT NULL,
    changed_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    ) PRIMARY KEY (workspace_id)"
  log "tr_fastpath_workspace: created"
fi

if table_exists tr_fastpath_member; then
  log "tr_fastpath_member: already present"
else
  apply_ddl "CREATE TABLE tr_fastpath_member (
    address STRING(256) NOT NULL,
    epoch INT64 NOT NULL,
    roles ARRAY<STRING(16)> NOT NULL,
    state STRING(16) NOT NULL,
    started_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    heartbeat_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    CONSTRAINT tr_fastpath_member_state CHECK (state IN ('serving', 'leaving', 'withdrawn')),
    ) PRIMARY KEY (address)"
  log "tr_fastpath_member: created"
fi
if table_exists tr_fastpath_edge_decide; then
  log "tr_fastpath_edge_decide: already present"
else
  apply_ddl "CREATE TABLE tr_fastpath_edge_decide (
    workspace_id STRING(64) NOT NULL,
    cloud STRING(16) NOT NULL,
    region STRING(32) NOT NULL,
    decide BOOL NOT NULL,
    changed_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    ) PRIMARY KEY (workspace_id, cloud, region)"
  log "tr_fastpath_edge_decide: created"
fi
if table_exists tr_fastpath_workspace_hold; then
  log "tr_fastpath_workspace_hold: already present"
else
  apply_ddl "CREATE TABLE tr_fastpath_workspace_hold (
    workspace_id STRING(64) NOT NULL,
    reason STRING(16) NOT NULL,
    detail STRING(MAX),
    held_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    CONSTRAINT tr_fastpath_workspace_hold_reason CHECK (reason IN ('operator', 'watch', 'backfill', 'paused',
    'kill', 'pause', 'armed')),
    CONSTRAINT tr_fastpath_workspace_hold_rows CHECK ((workspace_id = '*') = (reason = 'kill')
    AND (workspace_id = '#pause') = (reason = 'pause') AND (workspace_id = '#armed') = (reason = 'armed')),
    ) PRIMARY KEY (workspace_id)"
  log "tr_fastpath_workspace_hold: created"
fi

if table_exists tr_fastpath_kill; then
  log "tr_fastpath_kill: already present"
else
  apply_ddl "CREATE TABLE tr_fastpath_kill (
    kill_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),
    ) PRIMARY KEY (kill_at)"
  log "tr_fastpath_kill: created"
fi
log "done"
